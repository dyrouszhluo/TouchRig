"""Compare two server-captured walkthroughs without judging the pictured change."""

from __future__ import annotations

from hmac import compare_digest
import re

from .android_ui import PACKAGE, RESOURCE_ID
from .runtime_contract import ENDPOINTS
from .session_protocol import DIGEST, SESSION_ID, finite
from .timeline import _symbol


_IOS_RUNTIME = re.compile(r"com\.apple\.CoreSimulator\.SimRuntime\.iOS-[0-9]+(?:-[0-9]+)*")
_IOS_DEVICE = re.compile(r"com\.apple\.CoreSimulator\.SimDeviceType\.(iPhone|iPad)[A-Za-z0-9.-]*")
_BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")
_ANDROID_SERIAL = re.compile(r"emulator-[0-9]{4}")
_ANDROID_PACKAGE = re.compile(PACKAGE)
_ANDROID_MODEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_ANDROID_RUNTIME = re.compile(r"Android [0-9]{1,3}(?:\.[0-9]{1,3}){0,2}")
_OBSERVATIONS = ("lifecycle", "runtime.baseline", "runtime.changed", "runtime.log", "runtime.process-changed")
_INSPECTIONS = {"runtime": "inspect", "gatt": "inspect", "pencil": "status", "debug": "status"}
_SIMPLE_ACTIONS = {"runtime": ("reset",), "gatt": ("advertise", "scan", "connect", "disconnect", "reset"),
                   "pencil": ("clear", "undo")}


class _Ineligible(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Ineligible(reason)


def _record(value):
    return value if type(value) is dict else {}


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _integer(value, first=0):
    return type(value) is int and first <= value < 2**53


def _text(value, maximum):
    return type(value) is str and 0 < len(value) <= maximum and value.isprintable() and bool(value.strip())


def _ios_target(device):
    app = _record(device.get("app"))
    return (device.get("demo") is False and device.get("model") in ("iphone", "ipad")
            and _matches(SESSION_ID, device.get("sessionId")) and _matches(_BUNDLE, device.get("bundleId"))
            and set(app) == {"path", "scheme"} and _text(app["path"], 1024) and _text(app["scheme"], 128))


def _ios_build(build, model):
    device_type = build.get("deviceType")
    return (type(build.get("version")) is int and build["version"] == 1
            and build.get("status") == "measured" and build.get("configuration") == "Debug-iphonesimulator"
            and build.get("dataBaseline") == "disposable-empty" and _matches(_IOS_RUNTIME, build.get("runtime"))
            and _matches(_IOS_DEVICE, device_type) and _IOS_DEVICE.fullmatch(device_type)[1].lower() == model
            and all(_matches(DIGEST, build.get(key)) for key in ("sourceDigest", "appDigest", "envFingerprint")))


def _android_target(device):
    package = device.get("package")
    return (_matches(_ANDROID_SERIAL, device.get("serial")) and _matches(SESSION_ID, device.get("leaseId"))
            and _matches(_ANDROID_MODEL, device.get("model")) and _matches(_ANDROID_PACKAGE, package)
            and len(package) <= 240)


def _android_build(build):
    return (build.get("deviceType") == "emulator" and _matches(_ANDROID_RUNTIME, build.get("runtime"))
            and _matches(DIGEST, build.get("appDigest")))


def _compare_builds(card, frame, original_device, fresh_device, platform, source_digest):
    original = _record(card.get("build"))
    fresh = _record(frame.get("build"))
    if platform == "ios":
        _require(_ios_target(original_device) and _ios_target(fresh_device), "TARGET_UNAVAILABLE")
        _require(all(original_device[key] == fresh_device[key] for key in ("model", "bundleId", "app")),
                 "TARGET_CHANGED")
        _require(_ios_build(original, original_device["model"]), "ORIGINAL_BUILD_UNAVAILABLE")
        _require(_ios_build(fresh, fresh_device["model"]), "BUILD_UNAVAILABLE")
        _require(all(original[key] == fresh[key] for key in ("runtime", "deviceType", "envFingerprint")),
                 "ENV_CHANGED")
        _require(card.get("captureSourceDigest") == original["sourceDigest"], "ORIGINAL_BUILD_MISMATCH")
        _require(_matches(DIGEST, source_digest) and frame.get("captureSourceDigest") == fresh["sourceDigest"]
                 and source_digest == fresh["sourceDigest"], "STALE_SOURCE")
        _require(original["sourceDigest"] != fresh["sourceDigest"], "SOURCE_UNCHANGED")
    else:
        _require(_android_target(original_device) and _android_target(fresh_device)
                 and frame.get("package") == fresh_device["package"], "TARGET_UNAVAILABLE")
        _require(all(original_device[key] == fresh_device[key] for key in ("model", "package")),
                 "TARGET_CHANGED")
        _require(_android_build(original), "ORIGINAL_BUILD_UNAVAILABLE")
        _require(_android_build(fresh), "BUILD_UNAVAILABLE")
        _require(original["runtime"] == fresh["runtime"], "ENV_CHANGED")
    _require(original["appDigest"] != fresh["appDigest"], "BUILD_UNCHANGED")


def _viewport(frame, platform):
    expected = ("image/jpeg", "pt", "sameTurn") if platform == "ios" else ("image/png", "px", "verifiedWindow")
    _require(tuple(frame.get(key) for key in ("mimeType", "unit", "consistency")) == expected
             and frame.get("truncated") is False, "FRAME_UNVERIFIED")
    size = frame.get("width"), frame.get("height")
    _require(all(finite(value) and 0 < value <= 16384 for value in size), "FRAME_UNVERIFIED")
    return size


def _healthy_context(record):
    context = _record(record.get("context"))
    runtime = _record(context.get("runtime"))
    _require(runtime.get("state") == "connected" and runtime.get("freshness") == "fresh"
             and runtime.get("connected") is True and runtime.get("aligned") is True
             and runtime.get("gap") is False and "staleReason" not in runtime
             and _integer(runtime.get("ageMs")) and _integer(runtime.get("seq"), 1)
             and _matches(SESSION_ID, runtime.get("processInstance")),
             "RUNTIME_UNAVAILABLE")
    debugger = _record(context.get("debugger"))
    _require(debugger.get("state") == "detached" and debugger.get("used") is False
             and debugger.get("nativeCommandUsed") is False and "stopId" not in debugger, "DEBUGGER_UNCLEAN")
    timeline = _record(context.get("timeline"))
    events = timeline.get("events")
    _require(timeline.get("gap") is False and type(timeline.get("truncated")) is bool
             and type(events) is list and 0 < len(events) <= 32 and all(type(row) is dict for row in events),
             "TIMELINE_INCOMPLETE")
    _require("incident" not in timeline and not any(row.get("kind") in ("incident.frozen", "incident.confirmed")
                                                    for row in events), "TIMELINE_INCIDENT")
    _require(not any(row.get("kind") in ("runtime.gap", "runtime.log-gap") for row in events),
             "TIMELINE_INCOMPLETE")
    _require(not any(type(row.get("kind")) is str and row["kind"].startswith("debugger.") for row in events),
             "DEBUGGER_UNCLEAN")
    return runtime, timeline


def original_problem(card):
    """Explain why even an independently passing run needs more context."""
    try:
        _viewport(card["frame"], card["device"]["platform"])
        _healthy_context(card)
    except _Ineligible as error:
        return str(error)
    return None


def _compare_accounts(original, fresh):
    status = _record(original.get("login")).get("status")
    _require(status in ("signed-out", "signed-in") and status == _record(fresh.get("login")).get("status"),
             "ACCOUNT_MISMATCH")
    if status == "signed-in":
        before, after = original.get("accountProof"), fresh.get("accountProof")
        _require(_matches(DIGEST, before) and _matches(DIGEST, after) and compare_digest(before, after),
                 "ACCOUNT_MISMATCH")
    else:
        _require("accountProof" not in original and "accountProof" not in fresh, "ACCOUNT_MISMATCH")


def _action(row, platform):
    name, args = row.get("action"), row.get("args")
    _require(type(name) is str and type(args) is dict, "ACTION_UNSUPPORTED")
    operation = args.get("operation")
    if name == "snapshot" or (name in _INSPECTIONS and args == {"operation": _INSPECTIONS[name]}):
        return None
    if name == "tap":
        key = "target" if platform == "ios" else "resourceId"
        identifier = args.get(key)
        supported = _symbol(identifier) if platform == "ios" else _matches(RESOURCE_ID, identifier)
        _require(set(args) == {key} and supported, "ACTION_UNSUPPORTED")
        return name, identifier
    if name in ("tapPoint", "swipe"):
        keys = ("xPermille", "yPermille") if name == "tapPoint" else (
            "xPermille", "yPermille", "endXPermille", "endYPermille")
        _require(set(args) == set(keys) and all(_integer(args[key]) and args[key] <= 1000 for key in keys),
                 "ACTION_UNSUPPORTED")
        coordinates = tuple(args[key] for key in keys)
        _require(name == "tapPoint" or coordinates[:2] != coordinates[2:], "ACTION_UNSUPPORTED")
        return name, *coordinates
    if name == "runtime" and operation == "mock":
        _require(set(args) == {"operation", "endpoint", "outcome"} and _symbol(args["endpoint"])
                 and args["outcome"] in (*ENDPOINTS, "clear"), "ACTION_UNSUPPORTED")
        return name, operation, args["endpoint"], args["outcome"]
    _require(operation in _SIMPLE_ACTIONS.get(name, ()) and set(args) == {"operation"}, "ACTION_UNSUPPORTED")
    return name, operation


def _manual_actions(record, runtime, timeline, platform, captured_at, *, launched_after=0):
    _require(timeline["truncated"] is False and _integer(timeline.get("cursor"), 1), "TIMELINE_INCOMPLETE")
    events = timeline["events"]
    instance = runtime["processInstance"]
    cursor = timeline["cursor"] - len(events)
    _require(cursor >= 0, "TIMELINE_INCOMPLETE")
    actions = []
    pending = {}
    seen = set()
    baseline = False
    last_control = None
    active_control = None
    for row in events:
        cursor += 1
        kind, ts, seq = row.get("kind"), row.get("ts"), row.get("runtimeSeq")
        _require(_integer(row.get("cursor"), 1) and row["cursor"] == cursor and _integer(ts, 1)
                 and row.get("processInstance") == instance and _integer(seq, 1), "TIMELINE_INCOMPLETE")
        if kind == "runtime.baseline":
            _require(not baseline and seq == 1 and ts <= captured_at, "TIMELINE_INCOMPLETE")
            _require(ts > launched_after, "PROCESS_NOT_FRESH")
            baseline = True
        if kind in _OBSERVATIONS:
            continue
        action_id = row.get("actionId")
        _require(baseline and kind in ("action.started", "action.finished") and _matches(SESSION_ID, action_id)
                 and ts <= captured_at and seq <= runtime["seq"], "TIMELINE_INCOMPLETE")
        if kind == "action.started":
            _require(action_id not in seen, "TIMELINE_INCOMPLETE")
            seen.add(action_id)
            action = _action(row, platform)
            pending[action_id] = action
            if action is not None:
                _require(active_control is None, "TIMELINE_INCOMPLETE")
                active_control = last_control = action_id
                actions.append(action)
        else:
            _require(action_id in pending and row.get("ok") is True and "code" not in row, "TIMELINE_INCOMPLETE")
            if pending.pop(action_id) is not None:
                active_control = None
    _require(baseline and not pending and "actionId" in timeline and timeline["actionId"] == last_control
             and _integer(timeline.get("step")) and timeline["step"] == len(actions)
             and _integer(record.get("step")) and record["step"] == len(actions), "TIMELINE_INCOMPLETE")
    return actions


def compare(card: dict, frame: dict, *, source_digest: str | None = None, scenario: bool = False) -> dict:
    """Check Store.get() metadata against Store.frame()[0] before viewing the fix.

    The caller must supply the current iOS source digest and independently verify
    the assertion run before selecting scenario mode.
    """
    try:
        card, frame = _record(card), _record(frame)
        original_frame = _record(card.get("frame"))
        original_device, fresh_device = _record(card.get("device")), _record(frame.get("device"))
        platform = original_device.get("platform")
        _require(platform in ("ios", "android") and fresh_device.get("platform") == frame.get("platform") == platform,
                 "TARGET_CHANGED")
        original_at = original_frame.get("capturedAt")
        created_at = card.get("createdAt")
        captured_at = frame.get("capturedAt")
        _require(all(_integer(value, 1) for value in (original_at, created_at, captured_at))
                 and original_at <= created_at < captured_at, "INVALID_CAPTURE_TIME")
        _compare_builds(card, frame, original_device, fresh_device, platform, source_digest)
        _require(_viewport(original_frame, platform) == _viewport(frame, platform), "FRAME_CHANGED")
        original, original_timeline = _healthy_context(card)
        fresh, fresh_timeline = _healthy_context(frame)
        _require(original["processInstance"] != fresh["processInstance"], "PROCESS_UNCHANGED")
        _compare_accounts(original, fresh)
        if scenario is not True:
            _require(_symbol(original.get("route")) and original["route"] == fresh.get("route"), "ROUTE_CHANGED")
            previous = _manual_actions(card, original, original_timeline, platform, original_at)
            current = _manual_actions(frame, fresh, fresh_timeline, platform, captured_at, launched_after=created_at)
            _require(previous == current, "ACTIONS_CHANGED")
    except _Ineligible as error:
        return {"eligible": False, "reason": str(error)}
    return {"eligible": True, "reason": "COMPARABLE"}

"""Shared tool schemas for the control API and MCP."""

from math import isfinite

from . import extensions, stream_query

from .session_protocol import (
    BOOLEANS, CHOICES, INTS, MEDIA_DEFAULTS, OPTIONAL, POINT_RANGES,
    REQUIRED, SESSION_ID, START_DEFAULTS, STRINGS,
)

SESSION_TOOL_PREFIX = "apploop_session_"

NONEMPTY = {"type": "string", "minLength": 1}
ARTIFACT_LIMIT = 1024 * 1024


def _tool(name, description, properties=None, required=()):
    return {
        "name": "apploop_" + name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = [
    _tool("doctor", "Check project and local execution capabilities."),
    _tool("describe", "Read the local control API and its supported tools."),
    _tool("project_state", "Read scoped readiness, recent runs and unresolved work. No recovery or writes."),
    _tool("build", "Synchronously compile a trusted project into a Debug app bundle without a simulator session.", {
        "path": {**NONEMPTY, "description": "Project-relative Xcode project or workspace path."},
        "scheme": NONEMPTY,
        "variant": {"type": "string", "enum": ["fixed", "buggy"], "default": "fixed"},
    }),
    _tool("scenario_list", "List available scenarios for the selected project."),
    _tool("scenario_run", "Submit a scenario and return its current status.", {
        "scenario": NONEMPTY,
        "requestId": NONEMPTY,
        "fresh": {"type": "boolean", "default": False},
        "variant": {"type": "string", "enum": ["fixed", "buggy"], "default": "fixed"},
        "parentRun": NONEMPTY,
    }, ("scenario", "requestId")),
    _tool("run_status", "Read the status of a submitted run.", {"runId": NONEMPTY}, ("runId",)),
    _tool("run_report", "Read the final report of a completed run.", {"runId": NONEMPTY}, ("runId",)),
    _tool("run_cancel", "Request cancellation of a submitted run.", {
        "runId": NONEMPTY,
        "requestId": NONEMPTY,
    }, ("runId", "requestId")),
    _tool("artifact_read", "Read a chunk of a reported artifact as base64.", {
        "runId": NONEMPTY,
        "artifactId": NONEMPTY,
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": ARTIFACT_LIMIT,
                  "default": ARTIFACT_LIMIT},
    }, ("runId", "artifactId")),
]


_SESSION_DESCRIPTIONS = {
    "timeline": "Read list, explain with actionId, or incident. Works after a session exits. Check missing and gap.",
    "debug": ("Debug only this session's launched app. Use status, attach, breakpoints, pause, stack, scopes, "
              "variables, next, stepIn/Out, continue, detach. Supply requestId for writes only. "
              "Inspect the current stopId for each stop. No raw interpreter commands."),
    "stream": stream_query.DESCRIPTION,
    "runtime": "Inspect registered RuntimeKit observations or perform a test action, mock or reset.",
    "gatt": "Operate the app's virtual BLE GATT peripheral. Does not use the Bluetooth radio.",
    "gallery": "Import @sample, @movie or a project asset relative to apploop/media into this simulator.",
    "devices": "Check camera and microphone availability and authorization without prompting.",
    "list": "List recent simulator sessions for the selected project.",
    "start": "Start a detached simulator session for a trusted project or the bundled Input Lab.",
    "preview": "Read one transient JPEG. Requires allowPreview: true and a session started with preview enabled.",
    "status": "Read the current status of a simulator session.",
    "events": "Read session events after the supplied sequence number.",
    "stop": "Request cleanup of a simulator session. Safe to repeat.",
    "source": "Replace both the camera and microphone sources. Supply allowDevice for every physical source request.",
    "pencil": "Submit a complete Pencil stroke or hover sequence, clear or undo ink, or read its status.",
    "tap": "Tap a visible accessibility target in the session.",
    "snapshot": "List identifiers or supply check and target together for a UIKit hit or single-line text check. Read receipt.check.status.",
}


def _points_schema():
    properties = {}
    for name, upper in POINT_RANGES.items():
        field = {"type": "number", "minimum": 0}
        if isfinite(upper):
            field["maximum"] = upper
        properties[name] = field
    properties["phase"] = {
        "type": "string",
        "enum": ["down", "move", "up", "cancel", "hover", "hoverEnd"],
    }
    return {
        "type": "array",
        "minItems": 1,
        "maxItems": 2048,
        "items": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


def _session_tool(action, description):
    required = REQUIRED[action]
    defaults = {"start": START_DEFAULTS, "source": MEDIA_DEFAULTS, "events": {"after": 0}}.get(action, {})
    properties = {}
    for key in sorted(required | OPTIONAL.get(action, set())):
        if action == "timeline" and key != "sessionId":
            from .trace_tools import FIELDS
            field = dict(FIELDS[key])
        elif key == "breakpoints":
            from .debug_session import BREAKPOINTS
            field = BREAKPOINTS
        elif action == "debug" and key in ("operation", "params"):
            from .debug_session import OPERATIONS as DEBUG_OPS, PARAMS
            field = {"type": "string", "enum": list(DEBUG_OPS)} if key == "operation" else PARAMS
        elif action == "stream" and key == "operation":
            field = {"type": "string", "enum": list(stream_query.READS)}
        elif action == "stream" and key in stream_query.FIELDS:
            field = dict(stream_query.FIELDS[key])
        elif key in INTS:
            low, high = INTS[key]
            field = {"type": "integer", "minimum": low, "maximum": high}
        elif key in BOOLEANS:
            field = {"type": "boolean"}
        elif key in CHOICES:
            field = {"type": "string", "enum": list(CHOICES[key])}
        elif key == "sessionId":
            field = {**NONEMPTY, "pattern": "^" + SESSION_ID.pattern + "$"}
        elif key == "operation":
            from .runtime_contract import OPERATIONS
            field = {"type": "string", "enum": list(OPERATIONS[action])}
        elif key == "params":
            if action == "gatt":
                props = {"characteristic": {"type": "string", "enum": ["FFF1", "2A37"]},
                         "value": {"type": "integer", "minimum": 0, "maximum": 255}}
            else:
                symbol = {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,64}$"}
                props = {"name": symbol, "endpoint": symbol, "args": {"type": "object",
                         "additionalProperties": symbol, "maxProperties": 16},
                         "outcome": {"type": "string", "enum": ["success", "http-500", "timeout", "clear"]}}
            field = {"type": "object", "properties": props, "additionalProperties": False}
        elif key == "points":
            field = _points_schema()
        else:
            field = {**NONEMPTY, "maxLength": STRINGS[key]}
        if key not in required and key in defaults:
            field["default"] = defaults[key]
        properties[key] = field

    tool = _tool("session_" + action, description, properties, sorted(required))
    if action == "snapshot":
        tool["inputSchema"].update({
            "if": {"required": ["check"]}, "then": {"required": ["target"]},
            "else": {"not": {"required": ["target"]}},
        })
    if action == "pencil":
        tool["inputSchema"].update(
            {
                "if": {"properties": {"action": {"const": "stroke"}}},
                "then": {"required": ["points"]},
                "else": {"not": {"required": ["points"]}},
            }
        )
    return tool


TOOLS.extend(_session_tool(action, description) for action, description in _SESSION_DESCRIPTIONS.items())

TOOLS.extend(extensions.TOOLS)

"""Command-line adapters for the session API and interactive surfaces."""

import json
import os
from pathlib import Path
import stat
import sys
import uuid

from .catalog import SESSION_TOOL_PREFIX
from .session_protocol import CHOICES, REQUIRED, REQUEST_LIMIT, SessionError, failure, invalid


def _media_options(parser, *, required=False):
    for key in ("camera", "microphone"):
        parser.add_argument(f"--{key}", choices=CHOICES[key], required=required)
    for key in ("duration", "fps", "tone", "seed"):
        parser.add_argument(f"--{key}", type=int)
    parser.add_argument(
        "--allow-device", dest="allowDevice", action="store_true", default=None,
        help="Explicitly allow physical input for this request",
    )


def add_parsers(subparsers):
    session = subparsers.add_parser("session", help="Manage detached simulator input sessions")
    actions = session.add_subparsers(dest="session_action", required=True)
    commands = {
        "devices": "Check input device availability and authorization",
        "authorize": "Request permission for selected physical inputs without streaming",
        "list": "List recent sessions",
        "start": "Start a session",
        "preview": "Read one simulator preview frame",
        "status": "Read session status",
        "events": "Read session events",
        "stop": "Request session cleanup",
        "source": "Replace camera and microphone sources",
        "pencil": "Submit Pencil input or inspect Pencil status",
        "tap": "Tap a visible accessibility target",
        "snapshot": "List visible accessibility elements",
        "debug": "Debug this session's app through LLDB",
        "lldb": "Run an explicitly authorized command on the local stopped debugger (terminal only)",
        "timeline": "Inspect recent actions or a retained incident",
        "stream": "Read or wait for live RuntimeKit state",
        "runtime": "Inspect or control an app with RuntimeKit",
        "gatt": "Control a virtual BLE peripheral in the target app",
        "gallery": "Import a sample or a project photo/video",
    }
    for action, help_text in commands.items():
        parser = actions.add_parser(action, help=help_text, allow_abbrev=False)
        if "sessionId" in REQUIRED.get(action, set()):
            parser.add_argument("sessionId", metavar="SESSION_ID")
        if "requestId" in REQUIRED.get(action, set()):
            parser.add_argument("--request-id", dest="requestId", metavar="ID")

        if action == "authorize":
            parser.add_argument("--camera", action="store_true")
            parser.add_argument("--microphone", action="store_true")
            parser.add_argument("--allow-device", dest="allowDevice", action="store_true")
        elif action == "start":
            parser.add_argument("--debug", default=None, action="store_true", help="Attach LLDB before launch")
            parser.add_argument("--breakpoints", type=json.loads, help="Initial Debug breakpoints (JSON array)")
            parser.add_argument("--stop-on-entry", dest="stopOnEntry", default=None, action="store_true")
            parser.add_argument("--demo", action="store_true", default=None, help="Build the bundled Input Lab")
            parser.add_argument("--model", choices=CHOICES["model"])
            parser.add_argument("--name")
            parser.add_argument("--path", help="Project-relative .xcodeproj or .xcworkspace path")
            parser.add_argument("--scheme")
            parser.add_argument("--ttl", type=int, help="Session lifetime in seconds")
            parser.add_argument("--preview", dest="allowPreview", action="store_true", default=None,
                                help="Enable simulator preview in Canvas")
            _media_options(parser)
        elif action == "preview":
            parser.add_argument("--allow-preview", dest="allowPreview", action="store_true",
                                help="Explicitly allow reading one preview frame")
        elif action == "source":
            _media_options(parser, required=True)
        elif action == "pencil":
            parser.add_argument("--action", choices=CHOICES["action"], default="stroke")
            parser.add_argument("--points", metavar="FILE",
                                help="Read the stroke JSON array from FILE or - for stdin")
        elif action == "debug":
            from .debug_session import OPERATIONS
            parser.add_argument("operation", choices=OPERATIONS)
            parser.add_argument("--params", type=json.loads, help="JSON debugger arguments")
            parser.add_argument("--request-id", dest="requestId")
        elif action == "lldb":
            parser.add_argument("sessionId", metavar="SESSION_ID")
            parser.add_argument("--allow-native-command", action="store_true", required=True)
            parser.add_argument("--allow-expression", action="store_true",
                                help="Enter one potentially state-changing expression in the local terminal")
        elif action == "timeline":
            from .trace_tools import OPERATIONS
            parser.add_argument("operation", choices=OPERATIONS)
            parser.add_argument("--after", type=int)
            parser.add_argument("--limit", type=int)
            parser.add_argument("--action-id", dest="actionId")
        elif action == "stream":
            from .stream_query import READS
            parser.add_argument("operation", choices=READS)
            parser.add_argument("--after", type=int, help="Last seen state sequence")
            parser.add_argument("--process-instance", dest="processInstance", help="Instance from snapshot")
            parser.add_argument("--timeout-ms", dest="timeoutMs", type=int, help="Wait up to 5000 ms")
            parser.add_argument("--limit", type=int, help="Return at most 1–20 changes")
            parser.add_argument("--where", type=json.loads, help='One match, e.g. {"login.status":"signed-in"}')
        elif action in ("runtime", "gatt"):
            from .runtime_contract import OPERATIONS
            parser.add_argument("operation", choices=OPERATIONS[action])
            parser.add_argument("--params", type=json.loads, help="JSON action parameters")
        elif action == "gallery":
            parser.add_argument("asset", help="@sample, @movie, or a file relative to apploop/media/")
        elif action == "events":
            parser.add_argument("--after", type=int, help="Return events after this sequence number")
        elif action == "snapshot":
            parser.add_argument("--check", choices=CHOICES["check"], help="Check a UIKit control or single-line label")
            parser.add_argument("--target", help="Accessibility identifier required with --check")
        elif action == "tap":
            parser.add_argument("target", metavar="TARGET")

    canvas = subparsers.add_parser("canvas", help="Serve AppLoop Canvas locally", allow_abbrev=False)
    scope = canvas.add_mutually_exclusive_group()
    scope.add_argument("--port", type=int, default=0, help="Port to bind (default: any available port)")
    scope.add_argument("--mobile-demo", metavar="AVD",
                       help="Run bundled iPad and Android labs offline for 15 minutes in a temporary workspace")
    canvas.add_argument("--pencil", action="store_true",
                        help="Open the virtual mouse Pencil in Studio without starting a simulator")
    canvas.add_argument("--no-open", action="store_true", help="Skip opening a browser")

    pad = subparsers.add_parser("pad", help="Serve the Pencil input pad for a session", allow_abbrev=False)
    pad.add_argument("session_id", metavar="SESSION_ID")
    pad.add_argument("--bind", default="127.0.0.1")
    pad.add_argument("--port", type=int, default=0, help="Port to bind (default: any available port)")
    pad.add_argument("--seconds", type=int, default=600, help="Pad lifetime in seconds")
    pad.add_argument("--allow-lan", action="store_true", help="Explicitly allow a non-loopback bind")


def _read_points(path):
    try:
        if path == "-":
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            data = stream.read(REQUEST_LIMIT + 1)
            if isinstance(data, str):
                data = data.encode("utf-8")
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise invalid("points")
                data = stream.read(REQUEST_LIMIT + 1)
        if len(data) > REQUEST_LIMIT:
            raise invalid("points")
        return json.loads(data)
    except (OSError, ValueError, RecursionError):
        raise invalid("points") from None


def call(engine, args):
    action = args.session_action
    if action == "authorize":
        from . import live

        return live.authorize(camera=args.camera, microphone=args.microphone, allow_device=args.allowDevice)
    params = {
        key: value for key, value in vars(args).items()
        if key not in {"cmd", "session_action", "project", "json"} and value is not None
    }
    if action == "lldb":
        from .sessions import local_lldb
        return local_lldb(engine.project, args.sessionId, args.allow_native_command, expression=args.allow_expression)
    if action == "debug":
        from .debug_session import writes
        options = params.get("params", {})
        if type(options) is dict and writes(params["operation"], options):
            params.setdefault("requestId", uuid.uuid4().hex)
    if "requestId" in REQUIRED[action] and "requestId" not in params:
        params["requestId"] = uuid.uuid4().hex
    if action == "pencil":
        try:
            if args.action == "stroke":
                if args.points is None and sys.stdin.isatty():
                    raise invalid("points")
                params["points"] = _read_points(args.points if args.points is not None else "-")
            elif "points" in params:
                raise invalid("points")
        except SessionError as exc:
            return failure(exc)
    return engine.call(SESSION_TOOL_PREFIX + action, params)


def launch(project: Path, args):
    if args.cmd == "canvas":
        if args.mobile_demo is not None:
            if args.pencil:
                print("Choose either --mobile-demo or --pencil.", file=sys.stderr)
                return 2
            from integration.mobile.lab import run
            return run(args.mobile_demo, open_browser=not args.no_open)
        from .studio import serve

        return serve(project, port=args.port, open_browser=not args.no_open, pencil=args.pencil)

    from .pad import serve

    return serve(project, args.session_id, bind=args.bind, port=args.port,
                 seconds=args.seconds, allow_lan=args.allow_lan)

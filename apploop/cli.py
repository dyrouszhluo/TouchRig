from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

EXIT_OK = 0
EXIT_ASSERTION = 1
EXIT_CONFIG = 2
EXIT_CAPABILITY = 3
EXIT_EXECUTION = 4
EXIT_CANCELLED = 5

_CHUNK_LIMIT = 65536


def _extract_global_opts(argv: Sequence[str]) -> Tuple[Optional[str], bool, List[str]]:
    project: Optional[str] = None
    as_json = False
    rest: List[str] = []
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            rest.extend(argv[i:])
            break
        if tok == "--json":
            as_json = True
            i += 1
        elif tok == "--project":
            if i + 1 >= n:
                raise ValueError("--project requires a path")
            project = argv[i + 1]
            i += 2
        elif tok.startswith("--project="):
            val = tok.split("=", 1)[1]
            if not val:
                raise ValueError("--project requires a path")
            project = val
            i += 1
        else:
            rest.append(tok)
            i += 1
    return project, as_json, rest


def _build_parser() -> argparse.ArgumentParser:
    from . import __version__
    from .profiles import PROFILES

    p = argparse.ArgumentParser(
        prog="apploop",
        description="TouchRig mobile development, verification and release tools (apploop CLI).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--project", help="Project root directory (default: current directory)")
    p.add_argument("--json", action="store_true", help="Emit raw JSON output")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="Check local environment and capabilities")
    desc = sub.add_parser("describe", help="Describe engine protocol and available tools")
    desc.add_argument("--profile", choices=PROFILES, default="all")

    project = sub.add_parser("project", help="Inspect the selected project")
    project_commands = project.add_subparsers(dest="project_cmd", required=True)
    state = project_commands.add_parser(
        "state", help="Read readiness, open issues and recent work without side effects")
    state.add_argument("--profile", choices=PROFILES, default="all")

    transfer = project_commands.add_parser("handoff", help="Exchange historical failure facts between linked worktrees")
    actions = transfer.add_subparsers(dest="transfer", required=True)
    export = actions.add_parser("export", help="Write a new facts file outside this clean worktree")
    export.add_argument("--run-id", required=True)
    export.add_argument("--output", required=True)
    inspect = actions.add_parser("inspect", help="Check a facts file and independently supplied digest, without import")
    inspect.add_argument("--file", required=True)
    inspect.add_argument("--sha256", required=True)

    sc = sub.add_parser("scenario", help="List or run scenarios")
    sc_sub = sc.add_subparsers(dest="scenario_cmd")
    sc_sub.add_parser("list", help="List available scenarios")
    sc_run = sc_sub.add_parser("run", help="Run a scenario")
    sc_run.add_argument("name", help="Scenario name")
    sc_run.add_argument("--variant", choices=["fixed", "buggy"], default="fixed")
    sc_run.add_argument("--request-id", dest="request_id", default=None)
    sc_run.add_argument("--fresh", action="store_true")
    sc_run.add_argument("--async", dest="run_async", action="store_true")
    sc_run.add_argument("--parent-run", dest="parent_run", default=None)
    sc_run.add_argument("--require-fix", action="store_true",
                        help="Fail a synchronous fresh rerun unless it clears its parent UI regression")
    sc_run.add_argument("--junit", default=None, help="Write JUnit XML report to PATH")
    sc_run.add_argument("--export", default=None, help="Export report, junit, and artifacts to DIR")

    rn = sub.add_parser("run", help="Inspect or cancel runs")
    rn_sub = rn.add_subparsers(dest="run_cmd")
    for name in ("status", "report"):
        sp = rn_sub.add_parser(name, help=f"Get run {name}")
        sp.add_argument("run_id", help="Run ID")
    rn_cancel = rn_sub.add_parser("cancel", help="Cancel a running job")
    rn_cancel.add_argument("run_id", help="Run ID")
    rn_cancel.add_argument("--request-id", dest="request_id", default=None)

    art = sub.add_parser("artifact", help="Read run artifacts")
    art_sub = art.add_subparsers(dest="artifact_cmd")
    art_read = art_sub.add_parser("read", help="Read an artifact chunk")
    art_read.add_argument("run_id", help="Run ID")
    art_read.add_argument("artifact_id", help="Artifact filename")
    art_read.add_argument("--offset", type=int, default=None)
    art_read.add_argument("--limit", type=int, default=None)

    mcp = sub.add_parser("mcp", help="MCP server commands")
    mcp_sub = mcp.add_subparsers(dest="mcp_cmd")
    serve = mcp_sub.add_parser("serve", help="Run stdio MCP server")
    serve.add_argument("--profile", choices=PROFILES, default="all")

    bld = sub.add_parser("build", help="Discover and build an Xcode project")
    bld.add_argument("--scheme", default=None, help="Xcode scheme name")
    bld.add_argument("--path", default=None, help="Relative path to .xcodeproj")
    bld.add_argument("--variant", choices=["fixed", "buggy"], default="fixed")

    from . import session_commands

    from . import extensions, setup_cli
    session_commands.add_parsers(sub)
    extensions.add_parsers(sub)
    sub.add_parser("runner-receive", help="Receive one approved job on a configured Mac via stdio")
    setup_cli.add_parser(sub)
    return p


def _create_engine(project: Path) -> Any:
    from .core import Engine

    return Engine(project)


def _render_junit(report: Dict[str, Any]) -> str:
    from .reports import junit

    return junit(report)


def _validate_safe_filename(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError(f"Unsafe artifact filename: {name!r}")
    return name


def _write_exclusive(base: Path, filename: str, data: bytes) -> Path:
    _validate_safe_filename(filename)
    target = base / filename
    if target.parent.resolve() != base:
        raise ValueError(f"Path escape detected: {filename!r}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(target), flags, 0o644)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing file: {target}")
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return target


def _export_run(engine: Any, run_id: str, report: Dict[str, Any], export_dir: Path) -> None:
    if export_dir.is_symlink():
        raise ValueError(f"Export directory cannot be a symlink: {export_dir}")
    if export_dir.exists() and not export_dir.is_dir():
        raise ValueError(f"Export path is not a directory: {export_dir}")
    export_dir.mkdir(parents=True, exist_ok=True)
    base = export_dir.resolve()

    report_bytes = (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _write_exclusive(base, "report.json", report_bytes)

    junit_xml = _render_junit(report)
    _write_exclusive(base, "junit.xml", junit_xml.encode("utf-8"))

    for item in report.get("artifacts") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        aid = _validate_safe_filename(item["id"])
        if aid in ("report.json", "junit.xml"):
            raise ValueError(f"Artifact name collides with reserved export file: {aid}")
        buf = bytearray()
        offset = 0
        while True:
            res = engine.call(
                "apploop_artifact_read",
                {"runId": run_id, "artifactId": aid, "offset": offset, "limit": _CHUNK_LIMIT},
            )
            if "error" in res:
                msg = res["error"].get("message", "artifact read failed")
                raise RuntimeError(f"Failed reading artifact {aid}: {msg}")
            chunk = base64.b64decode(res.get("data", ""))
            buf.extend(chunk)
            offset += len(chunk)
            if res.get("eof", True) or len(chunk) == 0:
                break
        _write_exclusive(base, aid, bytes(buf))


def _write_junit_file(path: Path, report: Dict[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError(f"JUnit path cannot be a symlink: {path}")
    if path.exists() and path.is_dir():
        raise ValueError(f"JUnit path is a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    xml = _render_junit(report)
    path.write_text(xml, encoding="utf-8")


def _emit(payload: Dict[str, Any], as_json: bool, stream: Any = None) -> None:
    out = stream if stream is not None else sys.stdout
    if as_json:
        out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return
    if "error" in payload and isinstance(payload["error"], dict):
        err = payload["error"]
        out.write(f"Error [{err.get('code', 'ERROR')}]: {err.get('message', '')}\n")
        return
    if "outcome" in payload and "scenario" in payload:
        out.write(
            f"Scenario {payload.get('scenario')}: {payload.get('outcome')} "
            f"(exit={payload.get('exitCode')}, runId={payload.get('runId', '-')})\n"
        )
        if payload.get("replayed"):
            out.write("Replayed existing request. No new execution.\n")
        if payload.get("fixCheck"):
            out.write(f"Regression check: {payload['fixCheck']['reason']}\n")
        return
    if "scenarios" in payload and isinstance(payload["scenarios"], list):
        for sc in payload["scenarios"]:
            if isinstance(sc, dict):
                out.write(f"{sc.get('name', '')}\n")
        return
    if "state" in payload and "runId" in payload:
        out.write(
            f"Run {payload.get('runId')}: state={payload.get('state')} "
            f"done={payload.get('done')} exit={payload.get('exitCode')}\n"
        )
        return
    out.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _exit_code_of(res: Dict[str, Any], default: int = EXIT_OK) -> int:
    code = res.get("exitCode")
    if isinstance(code, int):
        return code
    if "error" in res:
        return EXIT_CONFIG
    return default


def _handle_build(project: Path, args: argparse.Namespace) -> Dict[str, Any]:
    from .build_product import build_product

    return build_product(project, path=args.path, scheme=args.scheme, variant=args.variant)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    engine_factory: Optional[Callable[[Path], Any]] = None,
    poll_interval: float = 0.05,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        project_str, as_json, cleaned = _extract_global_opts(raw_argv)
    except ValueError as exc:
        _emit({"error": {"code": "INVALID_ARGS", "message": str(exc)}, "exitCode": EXIT_CONFIG}, False, sys.stderr)
        return EXIT_CONFIG

    parser = _build_parser()
    if not cleaned:
        parser.print_help()
        return EXIT_OK

    try:
        args = parser.parse_args(cleaned)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_CONFIG
        return code

    project = Path(project_str).resolve() if project_str else Path.cwd().resolve()

    if args.cmd == "runner-receive":
        from .mac_runner import receive_stdio
        return receive_stdio()

    if args.cmd == "setup":
        from .setup_cli import run
        res = run(args, project)
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd == "build":
        res = _handle_build(project, args)
        _emit(res, as_json)
        return _exit_code_of(res, EXIT_OK if res.get("ok") else EXIT_EXECUTION)

    if args.cmd in ("canvas", "pad"):
        from . import session_commands

        try:
            return session_commands.launch(project, args)
        except ImportError:
            res = {
                "error": {"code": "MISSING_CAPABILITY", "message": f"AppLoop {args.cmd} is unavailable."},
                "exitCode": EXIT_CAPABILITY,
            }
            _emit(res, as_json, sys.stdout if as_json else sys.stderr)
            return EXIT_CAPABILITY

    factory = engine_factory or _create_engine
    engine = factory(project)

    if getattr(args, "approval", False):
        from .extensions import approve
        res = approve(engine, args)
        _emit(res, as_json)
        return _exit_code_of(res)

    if hasattr(args, "extension"):
        params = {key[4:]: value for key, value in vars(args).items() if key.startswith("opt_")}
        res = engine.call(args.extension, params)
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd == "session":
        from . import session_commands

        res = session_commands.call(engine, args)
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd == "doctor":
        res = engine.call("apploop_doctor", {})
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd == "project" and args.project_cmd == "handoff":
        from .handoff import handle
        res = handle(engine, args)
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd in ("describe", "project"):
        from .profiles import ProfileEngine
        name = "apploop_describe" if args.cmd == "describe" else "apploop_project_state"
        res = ProfileEngine(engine, args.profile).call(name, {})
        _emit(res, as_json)
        return _exit_code_of(res)

    if args.cmd == "mcp":
        if args.mcp_cmd != "serve":
            parser.parse_args(["mcp", "--help"])
            return EXIT_CONFIG
        from .mcp import serve
        from .profiles import ProfileEngine

        serve(engine if args.profile == 'all' else ProfileEngine(engine, args.profile))
        return EXIT_OK

    if args.cmd == "scenario":
        if args.scenario_cmd == "list":
            res = engine.call("apploop_scenario_list", {})
            _emit(res, as_json)
            return _exit_code_of(res)
        if args.scenario_cmd == "run":
            if args.require_fix and (not args.parent_run or not args.fresh or args.run_async):
                _emit({"error": {"code": "INVALID_ARGS",
                                 "message": "--require-fix needs --parent-run, --fresh and synchronous execution."},
                       "exitCode": EXIT_CONFIG}, as_json)
                return EXIT_CONFIG
            req_id = args.request_id or uuid.uuid4().hex
            call_args: Dict[str, Any] = {
                "scenario": args.name,
                "requestId": req_id,
                "variant": args.variant,
            }
            if args.fresh:
                call_args["fresh"] = True
            if args.parent_run:
                call_args["parentRun"] = args.parent_run
            res = engine.call("apploop_scenario_run", call_args)
            if "error" in res:
                _emit(res, as_json)
                return _exit_code_of(res, EXIT_CONFIG)
            if args.run_async:
                _emit(res, as_json)
                return _exit_code_of(res, EXIT_OK)

            run_id = res.get("runId")
            if not run_id:
                err = {"error": {"code": "PROTOCOL_ERROR", "message": "Missing runId in response"}, "exitCode": EXIT_EXECUTION}
                _emit(err, as_json)
                return EXIT_EXECUTION

            try:
                status = res
                while not status.get("done"):
                    if poll_interval > 0:
                        time.sleep(poll_interval)
                    status = engine.call("apploop_run_status", {"runId": run_id})
                    if "error" in status:
                        _emit(status, as_json)
                        return _exit_code_of(status, EXIT_EXECUTION)

                report = engine.call("apploop_run_report", {"runId": run_id})
            except KeyboardInterrupt:
                try:
                    cancellation = engine.call("apploop_run_cancel", {
                        "runId": run_id, "requestId": uuid.uuid4().hex,
                    })
                except KeyboardInterrupt:
                    cancellation = {"error": {"code": "INTERRUPTED", "message": "Cancellation interrupted."}}
                if "error" in cancellation:
                    error = cancellation["error"]
                    cancellation["error"] = {
                        **error, "message": f"{error['message']} Run ID {run_id}.",
                    }
                _emit({**cancellation, "runId": run_id, "exitCode": EXIT_CANCELLED}, as_json)
                return EXIT_CANCELLED
            if "error" in report:
                _emit(report, as_json)
                return _exit_code_of(report, EXIT_EXECUTION)

            if "replayed" in res:
                report = {**report, "replayed": res["replayed"]}
                if res["replayed"] and "fixCheck" in res:
                    report["fixCheck"] = res["fixCheck"]
            if args.require_fix and _exit_code_of(report) == EXIT_OK:
                if report.get("replayed") is not False or report.get("fixCheck", {}).get("regressionCleared") is not True:
                    report = {**report, "scenarioExitCode": EXIT_OK, "exitCode": EXIT_ASSERTION,
                              "fixRequired": True}

            try:
                if args.junit:
                    _write_junit_file(Path(args.junit), report)
                if args.export:
                    _export_run(engine, run_id, report, Path(args.export))
            except (ValueError, FileExistsError, OSError, RuntimeError) as exc:
                err = {"error": {"code": "EXPORT_FAILED", "message": str(exc)}, "exitCode": EXIT_CONFIG}
                _emit(err, as_json, sys.stderr if not as_json else sys.stdout)
                return EXIT_CONFIG

            _emit(report, as_json)
            return _exit_code_of(report, EXIT_OK)

        parser.parse_args(["scenario", "--help"])
        return EXIT_CONFIG

    if args.cmd == "run":
        if args.run_cmd == "status":
            res = engine.call("apploop_run_status", {"runId": args.run_id})
            _emit(res, as_json)
            return _exit_code_of(res)
        if args.run_cmd == "report":
            res = engine.call("apploop_run_report", {"runId": args.run_id})
            _emit(res, as_json)
            return _exit_code_of(res)
        if args.run_cmd == "cancel":
            req_id = args.request_id or uuid.uuid4().hex
            res = engine.call("apploop_run_cancel", {"runId": args.run_id, "requestId": req_id})
            _emit(res, as_json)
            return _exit_code_of(res)
        parser.parse_args(["run", "--help"])
        return EXIT_CONFIG

    if args.cmd == "artifact":
        if args.artifact_cmd == "read":
            call_args = {"runId": args.run_id, "artifactId": args.artifact_id}
            if args.offset is not None:
                if args.offset < 0:
                    err = {"error": {"code": "INVALID_ARGS", "message": "--offset must be >= 0"}, "exitCode": EXIT_CONFIG}
                    _emit(err, as_json)
                    return EXIT_CONFIG
                call_args["offset"] = args.offset
            if args.limit is not None:
                if args.limit <= 0:
                    err = {"error": {"code": "INVALID_ARGS", "message": "--limit must be > 0"}, "exitCode": EXIT_CONFIG}
                    _emit(err, as_json)
                    return EXIT_CONFIG
                call_args["limit"] = args.limit
            res = engine.call("apploop_artifact_read", call_args)
            _emit(res, as_json)
            return _exit_code_of(res)
        parser.parse_args(["artifact", "--help"])
        return EXIT_CONFIG

    parser.print_help()
    return EXIT_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())

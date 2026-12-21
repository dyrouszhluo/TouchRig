"""Client and stdio entry point for administrator-approved Mac runners."""

import json
import math
import os
import re
import select
import signal
import stat
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from .process_control import signal_group
from .extension_api import Fault, tool

LIMIT = 32 * 1024
MAX_ASSERTIONS = 100
MAX_STEP = 100_000
MAX_ASSERTION_COUNT = 10_000_000
IDENTIFIER = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}"
SCENARIO = r"[a-z0-9][a-z0-9-]{0,79}"
COMMIT = r"[0-9a-f]{40}"
JOB_ID = r"[0-9a-f]{32}"
ASSERTION_ID = r"[0-9a-f]{64}"
CANDIDATE_FIELDS = ("specDigest", "sourceDigest", "appDigest", "environmentDigest", "driversDigest")
OUTCOMES = {"cancelled", "error", "failed", "passed", "unavailable"}
CRASH_SIGNALS = ("SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGSEGV", "SIGTRAP", "SIGSYS")
CRASH_EXCEPTIONS = ("EXC_CRASH", "EXC_BAD_ACCESS", "EXC_BAD_INSTRUCTION", "EXC_ARITHMETIC",
                    "EXC_SOFTWARE", "EXC_BREAKPOINT", "EXC_RESOURCE", "EXC_GUARD")
CRASH_ARCHES = {"arm64", "arm64e", "x86_64"}
CRASH_SYMBOLICATIONS = {"matched", "no_app_frame", "unavailable"}
_BUILTIN_UPPER_CODES = (
    "APP_CRASHED",
    "APP_EXITED",
    "ASSERTION_FAILED",
    "BUILD_CLEANUP",
    "BUILD_FAILED",
    "BUILD_PRODUCT",
    "CANCELLED",
    "CAPABILITY_MISSING",
    "CLEANUP_FAILED",
    "EXECUTION_ERROR",
    "INVALID_ARGUMENTS",
    "INVALID_VARIANT",
    "RUNNER_CANCELLED",
    "RUNNER_CHECKOUT_FAILED",
    "RUNNER_CONFIG_INVALID",
    "RUNNER_DIRTY_SOURCE",
    "RUNNER_EXECUTION_FAILED",
    "RUNNER_INPUT_TIMEOUT",
    "RUNNER_JOB_NOT_FOUND",
    "RUNNER_LEASE_LOST",
    "RUNNER_NOT_APPROVED",
    "RUNNER_REQUEST_CONFLICT",
    "RUNNER_SLOT_BUSY",
    "RUNNER_SOURCE_UNAVAILABLE",
    "RUNNER_TIMED_OUT",
    "RUNNER_TRANSPORT_UNAVAILABLE",
    "RUNNER_UNAVAILABLE",
    "RUNNER_UNCONFIGURED",
    "RUNNER_WORKER_LOST",
    "RUNNER_WORKER_UNAVAILABLE",
    "RUNTIME_MISSING",
    "SCENARIO_NAME_COLLISION",
    "SIMULATOR_CLEANUP",
    "ENDPOINT_UNVERIFIED",
    "RESTART_PROCESS_RUNNING",
    "RESTART_CONTAINER_CHANGED",
    "SMOKE_CONFIG",
    "SMOKE_EXECUTION",
    "TARGET_PID_CHANGED",
    "TIMELINE_WRITE",
    "UI_ASSERTION",
    "UI_BRIDGE_BUILD",
    "UI_UNAVAILABLE",
)
SAFE_FAILURE_CODES = {
    **{code: code for code in _BUILTIN_UPPER_CODES},
    "endpoint_unverified": "ENDPOINT_UNVERIFIED",
    "restart_process_running": "RESTART_PROCESS_RUNNING",
    "restart_container_changed": "RESTART_CONTAINER_CHANGED",
    "ui_assertion": "UI_ASSERTION",
    "build_failed": "BUILD_FAILED",
    "build_product": "BUILD_PRODUCT",
    "build_cleanup": "BUILD_CLEANUP",
    "smoke_config": "SMOKE_CONFIG",
    "smoke_execution": "SMOKE_EXECUTION",
    "ui_bridge_build": "UI_BRIDGE_BUILD",
    "ui_unavailable": "UI_UNAVAILABLE",
    "target_pid_changed": "TARGET_PID_CHANGED",
    "capability_missing": "CAPABILITY_MISSING",
    "runtime_missing": "RUNTIME_MISSING",
    "simulator_cleanup": "SIMULATOR_CLEANUP",
    "timeline_write": "TIMELINE_WRITE",
}
SUBMIT = {
    "projectId": IDENTIFIER, "profile": IDENTIFIER, "commit": COMMIT,
    "scenario": SCENARIO, "requestId": IDENTIFIER,
}
ACTIONS = {
    "runner_submit": SUBMIT,
    **{f"runner_{action}": {"jobId": JOB_ID} for action in ("status", "report", "cancel")},
}
DESCRIPTIONS = {
    "runner_submit": "Submit a registered scenario at a clean, approved commit to a Mac runner.",
    "runner_status": "Get the current state of a submitted Mac runner job.",
    "runner_report": "Get the bounded evidence summary for a Mac runner job.",
    "runner_cancel": "Request cancellation of a submitted Mac runner job.",
}
TOOLS = [
    tool(name, DESCRIPTIONS[name],
         {key: {"type": "string", "pattern": "^" + pattern + "$"} for key, pattern in props.items()},
         required=tuple(props))
    for name, props in ACTIONS.items()
]


def map_failure_code(code):
    if not isinstance(code, str):
        return None
    return SAFE_FAILURE_CODES.get(code)


def sanitize_crash(crash):
    if not isinstance(crash, dict):
        return None
    result = {}
    sig = crash.get("signal")
    if sig in CRASH_SIGNALS:
        result["signal"] = sig
    exc = crash.get("exception")
    if exc in CRASH_EXCEPTIONS:
        result["exception"] = exc
    arch = crash.get("architecture")
    if isinstance(arch, str) and arch in CRASH_ARCHES:
        result["architecture"] = arch
    sym = crash.get("symbolication")
    if isinstance(sym, str) and sym in CRASH_SYMBOLICATIONS:
        result["symbolication"] = sym
    frames = crash.get("frames")
    frame_count = crash.get("frameCount")
    if type(frame_count) is int and 0 <= frame_count <= 1024:
        result["frameCount"] = frame_count
    elif isinstance(frames, list):
        result["frameCount"] = min(len(frames), 1024)
    return result or None


def sanitize_failure(
    failure, *, fallback_code=None, fallback_assertion_index=None, fallback_assertion_id=None
):
    raw = failure if isinstance(failure, dict) else {}
    result = {}
    code = map_failure_code(raw.get("code"))
    if code is None:
        code = map_failure_code(fallback_code)
    if code is not None:
        result["code"] = code
    step = raw.get("step")
    if type(step) is int and 0 <= step <= MAX_STEP:
        result["step"] = step
    assertion_index = raw.get("assertionIndex")
    if type(assertion_index) is int and 1 <= assertion_index <= MAX_ASSERTION_COUNT:
        result["assertionIndex"] = assertion_index
    elif type(fallback_assertion_index) is int and 1 <= fallback_assertion_index <= MAX_ASSERTION_COUNT:
        result["assertionIndex"] = fallback_assertion_index
    assertion_id = raw.get("assertionId")
    if isinstance(assertion_id, str) and re.fullmatch(ASSERTION_ID, assertion_id):
        result["assertionId"] = assertion_id
    elif isinstance(fallback_assertion_id, str) and re.fullmatch(ASSERTION_ID, fallback_assertion_id):
        result["assertionId"] = fallback_assertion_id
    if code == "APP_CRASHED":
        crash = sanitize_crash(raw.get("crash"))
        if crash is not None:
            result["crash"] = crash
    return result or None


def sanitize_evidence(evidence):
    if not isinstance(evidence, dict):
        raise ValueError("Invalid runner evidence")
    outcome = evidence.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        outcome = "error"
    exit_code = evidence.get("exitCode")
    expected = {"passed": 0, "failed": 1, "unavailable": 3, "error": 4, "cancelled": 4}
    if type(exit_code) is not int or exit_code != expected[outcome]:
        outcome, exit_code = "error", 4
    cleanup = "complete" if evidence.get("cleanup") == "complete" else "incomplete"

    raw_assertions = evidence.get("assertions")
    assertions = []
    valid_count = 0
    first_failing_index = None
    first_failing_assertion_id = None
    if isinstance(raw_assertions, list):
        for item in raw_assertions:
            if not isinstance(item, dict) or type(item.get("passed")) is not bool:
                continue
            valid_count += 1
            raw_index = item.get("index")
            index = raw_index if type(raw_index) is int and 1 <= raw_index <= MAX_ASSERTION_COUNT else valid_count
            if len(assertions) < MAX_ASSERTIONS:
                assertions.append({"index": index, "passed": item["passed"]})
            if not item["passed"] and first_failing_index is None:
                first_failing_index = index
                aid = item.get("assertionId")
                if isinstance(aid, str) and re.fullmatch(ASSERTION_ID, aid):
                    first_failing_assertion_id = aid

    raw_count = evidence.get("assertionCount")
    if type(raw_count) is int and len(assertions) <= raw_count <= MAX_ASSERTION_COUNT:
        assertion_count = max(raw_count, valid_count)
    else:
        assertion_count = valid_count
    truncated = assertion_count > len(assertions) or evidence.get("truncated") is True

    failure_code = map_failure_code(evidence.get("failureCode"))
    failure = sanitize_failure(
        evidence.get("failure"),
        fallback_code=failure_code,
        fallback_assertion_index=first_failing_index,
        fallback_assertion_id=first_failing_assertion_id,
    )
    if failure_code is None and failure is not None:
        failure_code = failure.get("code")

    if outcome == "passed" and (failure is not None or first_failing_index is not None
                                or cleanup != "complete" or not assertions):
        outcome, exit_code = "error", 4
    result = {
        "outcome": outcome,
        "exitCode": exit_code,
        "cleanup": cleanup,
        "failureCode": failure_code,
        "assertions": assertions,
        "assertionCount": assertion_count,
        "truncated": truncated,
    }
    if failure is not None:
        result["failure"] = failure
    candidate = evidence.get("candidate")
    if (outcome == "passed" and not truncated and isinstance(candidate, dict)
            and all(isinstance(candidate.get(key), str) and re.fullmatch(ASSERTION_ID, candidate[key])
                    for key in CANDIDATE_FIELDS)):
        result["candidate"] = {key: candidate[key] for key in CANDIDATE_FIELDS}
    return result


def admin_root():
    return Path.home().resolve() / ".apploop-admin" / "runner"


def _owned(path, directory=False):
    try:
        info = path.lstat()
    except OSError:
        return False
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    return kind(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o022 == 0


def config(role):
    root = admin_root()
    path = root / (role + ".json")
    if not all(_owned(folder, directory=True) for folder in (root.parent, root)) or not _owned(path):
        raise Fault("RUNNER_UNCONFIGURED", "A protected administrator runner configuration is required", 3)
    try:
        with path.open("rb") as stream:
            data = json.loads(_read_bounded(stream))
        if isinstance(data, dict) and data.get("version") == 1:
            return root, data
    except (ValueError, OSError, RecursionError):
        pass
    raise Fault("RUNNER_CONFIG_INVALID", "Runner configuration is invalid", 2)


def validate(name, args):
    rules = ACTIONS.get(name)
    if not isinstance(args, dict) or rules is None or set(args) != set(rules):
        raise Fault("INVALID_ARGUMENTS", "Runner request has unexpected or missing fields", 2)
    for key, pattern in rules.items():
        if not isinstance(args[key], str) or not re.fullmatch(pattern, args[key]):
            raise Fault("INVALID_ARGUMENTS", f"Invalid runner {key}", 2)


def safe_environment():
    env = {
        "HOME": str(Path.home().resolve()),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    return env


def bounded_command(command, *, env, cwd, data=None, timeout=15, limit=LIMIT):
    """Capture at most limit bytes and terminate the transport group on failure."""
    with subprocess.Popen(
        command, env=env, cwd=str(cwd), start_new_session=True,
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            if data is not None:
                # Protocol requests fit in a pipe before the peer has read anything.
                process.stdin.write(data)
                process.stdin.close()
            deadline = time.monotonic() + timeout
            output = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired(command[0], timeout)
                chunk = os.read(process.stdout.fileno(), min(8192, limit + 1 - len(output)))
                if not chunk:
                    return process.wait(timeout=max(0, deadline - time.monotonic())), bytes(output)
                output.extend(chunk)
                if len(output) > limit:
                    raise ValueError("Output too large")
        except BaseException:
            signal_group(process, signal.SIGKILL)
            raise


def git(project, *args):
    return bounded_command(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(project), *args],
        env=safe_environment(), cwd=project,
    )


def write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("." + uuid4().hex)
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(data, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_bounded(stream):
    data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Input too large")
    return data


def read_json(path):
    with path.open("rb") as stream:
        return json.loads(_read_bounded(stream))


def _inside(first, second):
    return first == second or second in first.parents


def _profile(root, cfg, project, project_id, profile):
    try:
        entry = cfg["projects"][project_id]
        path = Path(entry["path"])
        transport = entry["profiles"][profile]
        if (not path.is_absolute() or path.resolve() != project or
                _inside(root, project) or _inside(project, root)):
            raise ValueError
        if transport["transport"] == "local" and transport.get("trust") == "local-only":
            launcher = Path(transport["launcher"])
            if (launcher.is_absolute() and _owned(launcher) and
                    not _inside(launcher.resolve(), project) and os.access(launcher, os.X_OK)):
                return [str(launcher), "runner-receive"]
        elif transport["transport"] == "ssh":
            alias = transport["alias"]
            ssh_config = root / "ssh_config"
            if re.fullmatch(IDENTIFIER, alias) and _owned(ssh_config):
                return [
                    "/usr/bin/ssh", "-F", str(ssh_config), "-T", "-a", "-x",
                    "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
                    "-o", "EnableEscapeCommandline=no",
                    "-o", "PermitLocalCommand=no", "-o", "RequestTTY=no",
                    "-o", "ProxyCommand=none", "-o", "ProxyJump=none",
                    "-o", "ControlMaster=no", "-o", "ControlPath=none",
                    "-o", "ConnectTimeout=5", "--", alias, "apploop runner-receive",
                ]
    except (KeyError, TypeError, ValueError):
        pass
    raise Fault("RUNNER_NOT_APPROVED", "Project or runner profile is not registered", 3)


def _check_worktree(project, commit):
    try:
        root_code, top = git(project, "rev-parse", "--show-toplevel")
        head_code, head = git(project, "rev-parse", "--verify", "HEAD")
        status_code, changes = git(
            project, "-c", "core.fsmonitor=false", "status",
            "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none",
        )
        if (not (root_code or head_code or status_code) and Path(os.fsdecode(top.rstrip(b"\n"))) == project
                and head.strip().decode("ascii") == commit and not changes):
            return
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    raise Fault("RUNNER_DIRTY_SOURCE", "Submit the exact HEAD of a clean registered Git worktree", 2)


def _public_result(result, name):
    """Discard unrecognized peer fields, including messages beside the evidence."""
    state = result.get("state")
    if state not in (*OUTCOMES, "queued", "preparing", "running"):
        raise ValueError("Invalid job state")
    clean = {"jobId": result["jobId"], "state": state}
    for key, pattern in SUBMIT.items():
        if key in result:
            if not isinstance(result[key], str) or not re.fullmatch(pattern, result[key]):
                raise ValueError("Invalid job identity")
            clean[key] = result[key]
    for key in ("cancelRequested", "replayed"):
        if type(result.get(key)) is bool:
            clean[key] = result[key]
    updated = result.get("updatedAt")
    if type(updated) in (int, float) and 0 <= updated <= 2**53 and math.isfinite(updated):
        clean["updatedAt"] = updated
    code = result.get("exitCode")
    if type(code) is not int or code not in (0, 1, 3, 4):
        raise ValueError("Invalid job exit")
    clean["exitCode"] = code
    if result.get("outcome") in tuple(OUTCOMES):
        clean["outcome"] = result["outcome"]
    if result.get("cleanup") in ("complete", "incomplete"):
        clean["cleanup"] = result["cleanup"]
    if name == "runner_report":
        if result.get("evidence") is None:
            if state in OUTCOMES:
                raise ValueError("Terminal report lacks evidence")
            clean["evidence"] = None
        else:
            e = sanitize_evidence(result["evidence"])
            if e["exitCode"] != code or e["outcome"] != state:
                raise ValueError("Inconsistent evidence")
            clean.update(evidence=e, outcome=e["outcome"], cleanup=e["cleanup"])
    return clean


def _send(command, root, name, args):
    request = json.dumps({"version": 1, "action": name, "args": args}).encode("ascii") + b"\n"
    try:
        code, output = bounded_command(command, env=safe_environment(), cwd=root, data=request)
        response = json.loads(output)
        if code or not isinstance(response, dict) or response.get("version") != 1:
            raise ValueError
        if "error" in response:
            error = response["error"]
            reason = map_failure_code(error["code"])
            if reason and type(error["exitCode"]) is int and error["exitCode"] in (1, 2, 3, 4):
                raise Fault(reason, "The registered runner refused or could not complete this request.",
                            error["exitCode"])
            raise ValueError
        result = response["result"]
        if not isinstance(result, dict) or not re.fullmatch(JOB_ID, result["jobId"]):
            raise ValueError
        if name != "runner_submit" and result["jobId"] != args["jobId"]:
            raise ValueError
        return _public_result(result, name)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, subprocess.TimeoutExpired) as error:
        raise Fault("RUNNER_TRANSPORT_UNAVAILABLE", "The approved runner did not return a valid response", 3) from error


def handle(name, args, project, home):
    validate(name, args)
    project = project.resolve()
    root, cfg = config("client")
    if name == "runner_submit":
        route = {key: args[key] for key in ("projectId", "profile")}
        command = _profile(root, cfg, project, route["projectId"], route["profile"])
        _check_worktree(project, args["commit"])
        result = _send(command, root, name, args)
        write_json(home / "runner-routes" / (result["jobId"] + ".json"), route)
        return result
    try:
        route = read_json(home / "runner-routes" / (args["jobId"] + ".json"))
        command = _profile(root, cfg, project, route["projectId"], route["profile"])
    except (OSError, ValueError, TypeError, KeyError):
        raise Fault("RUNNER_JOB_NOT_FOUND", "The job is unknown to this AppLoop project", 3)
    return _send(command, root, name, args)


def receive_stdio():
    from .mac_runner_receiver import receive_stdio as receive
    return receive()

"""Client and stdio entry point for administrator-approved Mac runners."""

import json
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
IDENTIFIER = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}"
SCENARIO = r"[a-z0-9][a-z0-9-]{0,79}"
COMMIT = r"[0-9a-f]{40}"
JOB_ID = r"[0-9a-f]{32}"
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


def _send(command, root, name, args):
    request = json.dumps({"version": 1, "action": name, "args": args}).encode("ascii") + b"\n"
    try:
        code, output = bounded_command(command, env=safe_environment(), cwd=root, data=request)
        response = json.loads(output)
        if code or not isinstance(response, dict) or response.get("version") != 1:
            raise ValueError
        if "error" in response:
            error = response["error"]
            if (re.fullmatch(r"[A-Z0-9_]{1,80}", error["code"]) and isinstance(error["message"], str)
                    and len(error["message"]) <= 160 and error["exitCode"] in (1, 2, 3, 4)):
                raise Fault(error["code"], error["message"], error["exitCode"])
            raise ValueError
        result = response["result"]
        if not isinstance(result, dict) or not re.fullmatch(JOB_ID, result["jobId"]):
            raise ValueError
        if name != "runner_submit" and result["jobId"] != args["jobId"]:
            raise ValueError
        return result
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

"""Administrator-side receiver and asynchronous job lifecycle."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .extension_api import Fault
from .mac_runner import (
    ASSERTION_ID, COMMIT, IDENTIFIER, MAX_ASSERTIONS, config, git, map_failure_code,
    read_json, safe_environment, sanitize_evidence, sanitize_failure, validate, write_json,
)

MAX_REQUEST = 1024
TERMINAL = {"cancelled", "error", "failed", "passed", "unavailable"}
RUNTIME_ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def locked(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _registered(root, cfg, args):
    project_id, profile, commit, scenario = (
        args[key] for key in ("projectId", "profile", "commit", "scenario")
    )
    try:
        registration = cfg["projects"][project_id]
        settings = registration["profiles"][profile]
        repository = Path(registration["repository"])
        resources = settings["resources"]
        commits = settings["commits"]
        scenarios = settings["scenarios"]
        timeout = settings.get("timeoutSeconds", 600)
        if (not repository.is_absolute() or repository.resolve() != repository or
                not isinstance(resources, list) or not 1 <= len(resources) <= 16 or
                any(not isinstance(item, str) or not re.fullmatch(IDENTIFIER, item) for item in resources) or
                len(set(resources)) != len(resources) or not isinstance(commits, list) or
                any(not isinstance(item, str) or not re.fullmatch(COMMIT, item) for item in commits) or
                not isinstance(scenarios, list) or type(timeout) is not int or not 5 <= timeout <= 7200 or
                repository == root or root in repository.parents or repository in root.parents):
            raise ValueError
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise Fault("RUNNER_NOT_APPROVED", "Project or runner profile is not registered", 3) from error
    if commit not in commits or scenario not in scenarios:
        raise Fault("RUNNER_NOT_APPROVED", "Commit or scenario is not registered for this profile", 3)
    if not (repository / "objects").is_dir() or not (repository / "HEAD").is_file():
        raise Fault("RUNNER_SOURCE_UNAVAILABLE", "The registered source repository is unavailable", 3)
    return repository, resources, timeout


def _state(job, **updates):
    current = read_json(job / "job.json")
    if updates:
        current.update(updates, updatedAt=time.time())
        write_json(job / "job.json", current)
    return current


def _finish(
    job, outcome, exit_code, cleanup, failure=None, assertions=None,
    assertion_count=None, truncated=None, failure_detail=None, candidate=None,
):
    raw_evidence = {
        "outcome": outcome,
        "exitCode": exit_code,
        "cleanup": cleanup,
        "failureCode": failure,
        "assertions": assertions if assertions is not None else [],
        "candidate": candidate,
    }
    if assertion_count is not None:
        raw_evidence["assertionCount"] = assertion_count
    if truncated is not None:
        raw_evidence["truncated"] = truncated
    if failure_detail is not None:
        raw_evidence["failure"] = failure_detail
    evidence = sanitize_evidence(raw_evidence)
    return _state(job, state=evidence["outcome"], evidence=evidence)


def _summary(current, report=False):
    result = {"jobId": current["jobId"], **current["submission"],
              "state": current["state"], "updatedAt": current["updatedAt"],
              "cancelRequested": current["cancelRequested"], "exitCode": 0}
    if current["state"] in TERMINAL:
        evidence = sanitize_evidence(current["evidence"])
        result["outcome"] = evidence["outcome"]
        result["cleanup"] = evidence["cleanup"]
        if report:
            result["evidence"] = evidence
            result["exitCode"] = evidence["exitCode"]
    elif report:
        result["evidence"] = None
    return result


def _clear_job(job):
    # shutil on supported macOS/POSIX Python uses a directory-fd based traversal.
    workspace = job / "work"
    if workspace.is_symlink():
        workspace.unlink()
    elif workspace.exists():
        shutil.rmtree(workspace)


def _reconcile(job):
    current = _state(job)
    if current["state"] in TERMINAL:
        return current
    with (job / "worker.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return current
        try:
            _clear_job(job)
        except OSError:
            pass
        # A hard stop can bypass device cleanup. The pool lease expires on its own.
        return _finish(job, "unavailable", 3, "incomplete", "RUNNER_WORKER_LOST")


def _spawn(job, job_id):
    with (job / "worker.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        fd = stream.fileno()
        subprocess.Popen(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); "
             "from apploop.mac_runner_receiver import worker; worker(sys.argv[2], int(sys.argv[3]))",
             str(RUNTIME_ROOT), job_id, str(fd)],
            cwd=str(RUNTIME_ROOT), env=safe_environment(), pass_fds=(fd,),
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _submit(root, cfg, args):
    salt_path = root / "state" / "identity.json"
    if not salt_path.exists():
        write_json(salt_path, {"id": uuid4().hex})
    identity = read_json(salt_path)["id"]
    job_id = hashlib.sha256(json.dumps([identity, args["projectId"], args["requestId"]]).encode()).hexdigest()[:32]
    job = root / "state" / "jobs" / job_id
    if (job / "job.json").is_file():
        current = _state(job)
        if current["submission"] != args:
            raise Fault("RUNNER_REQUEST_CONFLICT", "Request ID is already bound to a different submission", 4)
        result = _summary(_reconcile(job))
        result["replayed"] = True
        return result

    _registered(root, cfg, args)
    initial = {
        "jobId": job_id, "submission": args, "state": "queued", "cancelRequested": False,
        "updatedAt": time.time(),
    }
    write_json(job / "job.json", initial)
    try:
        _spawn(job, job_id)
    except OSError:
        initial = _finish(job, "unavailable", 3, "complete", "RUNNER_WORKER_UNAVAILABLE")
    result = _summary(initial)
    result["replayed"] = False
    return result


def _dispatch(root, cfg, action, args):
    with locked(root / "state" / "runner.lock"):
        if action == "runner_submit":
            return _submit(root, cfg, args)
        job = root / "state" / "jobs" / args["jobId"]
        if not (job / "job.json").is_file():
            raise Fault("RUNNER_JOB_NOT_FOUND", "Runner job does not exist", 3)
        current = _reconcile(job)
        if action == "runner_cancel" and current["state"] not in TERMINAL:
            current = _state(job, cancelRequested=True)
        return _summary(current, report=action == "runner_report")


def receive_stdio():
    def input_timeout(*_args):
        raise Fault("RUNNER_INPUT_TIMEOUT", "Runner request was not received in time", 3)

    previous = signal.signal(signal.SIGALRM, input_timeout)
    signal.alarm(10)
    try:
        try:
            request = sys.stdin.buffer.readline(MAX_REQUEST + 1)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        if len(request) > MAX_REQUEST or not request.endswith(b"\n"):
            raise ValueError
        envelope = json.loads(request)
        if (not isinstance(envelope, dict) or set(envelope) != {"version", "action", "args"}
                or type(envelope["version"]) is not int or envelope["version"] != 1
                or not isinstance(envelope["action"], str)):
            raise ValueError
        action, args = envelope["action"], envelope["args"]
        validate(action, args)
        root, cfg = config("receiver")
        response = {"result": _dispatch(root, cfg, action, args)}
    except Fault as error:
        response = {"error": {"code": error.code, "message": error.message, "exitCode": error.exit_code}}
    except (ValueError, RecursionError):
        response = {"error": {"code": "INVALID_ARGUMENTS", "message": "Invalid runner request", "exitCode": 2}}
    except (OSError, KeyError, TypeError):
        response = {"error": {"code": "RUNNER_UNAVAILABLE", "message": "Runner state is unavailable", "exitCode": 3}}
    print(json.dumps({"version": 1, **response}, separators=(",", ":")))
    return 0


def _checkout(repository, commit, directory):
    directory.mkdir()
    try:
        for arguments in (
            ("init", "--quiet", "--template="),
            ("fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--", str(repository), commit),
            ("checkout", "--quiet", "--detach", commit),
        ):
            if git(directory, *arguments)[0] != 0:
                raise Fault("RUNNER_CHECKOUT_FAILED", "Could not check out the reviewed commit", 3)
        code, output = git(directory, "rev-parse", "--verify", "HEAD")
        if code or output.strip() != commit.encode("ascii"):
            raise Fault("RUNNER_CHECKOUT_FAILED", "Checked-out source did not match the reviewed commit", 3)
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        raise Fault("RUNNER_CHECKOUT_FAILED", "Could not check out the reviewed commit", 3) from error


def _evidence(report):
    if not isinstance(report, dict):
        report = {}
    code = report.get("exitCode")
    if type(code) is not int:
        code = 4
    outcome = {0: "passed", 1: "failed", 3: "unavailable"}.get(code, "error")
    raw_failure = report.get("failure")
    reason = map_failure_code(raw_failure.get("code")) if isinstance(raw_failure, dict) else None
    raw_assertions = report.get("assertions")
    assertions = []
    assertion_count = 0
    first_failing_index = None
    first_failing_assertion_id = None
    if isinstance(raw_assertions, list):
        for item in raw_assertions:
            if not isinstance(item, dict) or type(item.get("passed")) is not bool:
                continue
            assertion_count += 1
            if len(assertions) < MAX_ASSERTIONS:
                assertions.append({"index": assertion_count, "passed": item["passed"]})
            if not item["passed"] and first_failing_index is None:
                first_failing_index = assertion_count
                aid = item.get("assertionId")
                if isinstance(aid, str) and re.fullmatch(ASSERTION_ID, aid):
                    first_failing_assertion_id = aid
    truncated = assertion_count > MAX_ASSERTIONS
    failure_detail = sanitize_failure(
        raw_failure,
        fallback_code=reason,
        fallback_assertion_index=first_failing_index,
        fallback_assertion_id=first_failing_assertion_id,
    )
    if reason is None and failure_detail is not None:
        reason = failure_detail.get("code")
    cleanup = "complete" if report.get("cleanup") == "complete" else "incomplete"
    return (
        outcome,
        code if code in (0, 1, 3) else 4,
        cleanup,
        reason,
        assertions,
        assertion_count,
        truncated,
        failure_detail,
    )


def _candidate_evidence(report):
    acceptance, provenance = report.get("acceptance"), report.get("provenance")
    assertions = report.get("assertions")
    if (not isinstance(acceptance, dict) or not isinstance(provenance, dict)
            or provenance.get("status") != "measured" or provenance.get("configuration") != "Debug-iphonesimulator"
            or provenance.get("dataBaseline") != "disposable-empty"
            or not isinstance(assertions, list) or not 1 <= len(assertions) <= MAX_ASSERTIONS
            or acceptance.get("expectedAssertions") != len(assertions)):
        return None
    from .acceptance import assertion_id
    spec = acceptance.get("specDigest")
    if not isinstance(spec, str) or not re.fullmatch(ASSERTION_ID, spec):
        return None
    drivers = []
    for step, item in enumerate(assertions):
        if (not isinstance(item, dict) or item.get("step") != step or item.get("passed") is not True
                or item.get("assertionId") != assertion_id(spec, step)
                or item.get("driver") not in ("in-process", "xcuitest")):
            return None
        drivers.append(item["driver"])
    return {"specDigest": spec, "sourceDigest": provenance.get("sourceDigest"),
            "appDigest": provenance.get("appDigest"), "environmentDigest": provenance.get("envFingerprint"),
            "driversDigest": hashlib.sha256(json.dumps(drivers, separators=(",", ":")).encode()).hexdigest()}


def worker(job_id, lock_fd):
    # The inherited flock stays held for this process's whole lifetime.
    os.set_inheritable(lock_fd, False)
    from .pool import PoolContentionFault, leased
    from .runner import execute

    root, cfg = config("receiver")
    state = root / "state"
    job = state / "jobs" / job_id
    workspace = job / "work"
    result = ("error", 4, "incomplete", "RUNNER_EXECUTION_FAILED", [])
    candidate = None
    stop = False

    def terminate(*_args):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        with locked(state / "runner.lock"):
            submission = _state(job, state="preparing")["submission"]
        repository, resources, timeout = _registered(root, cfg, submission)
        deadline = time.monotonic() + timeout

        def stopped():
            return stop or _state(job)["cancelRequested"]

        with leased(state, resources, job_id=job_id, ttl=120) as lease:
            def cancelled():
                return stopped() or not lease.valid() or time.monotonic() >= deadline

            if not cancelled():
                workspace.mkdir(mode=0o700)
                os.environ["APPLOOP_HOME"] = str(workspace / "home")
                temp_dir = workspace / "tmp"
                temp_dir.mkdir()
                os.environ["TMPDIR"] = str(temp_dir)
                checkout = workspace / "source"
                _checkout(repository, submission["commit"], checkout)
                if not cancelled():
                    with locked(state / "runner.lock"):
                        _state(job, state="running")
                    report = execute(checkout, submission["scenario"], "fixed", workspace / "run",
                                     cancelled, lambda _stage: None)
                    result = _evidence(report)
                    if result[0] == "passed":
                        candidate = _candidate_evidence(report)
            cleanup = result[2] if result[3] != "RUNNER_EXECUTION_FAILED" else "complete"
            if not lease.valid():
                result = ("unavailable", 3, cleanup, "RUNNER_LEASE_LOST", [])
            elif stopped():
                result = ("cancelled", 4, cleanup, "RUNNER_CANCELLED", [])
            elif time.monotonic() >= deadline:
                result = ("error", 4, cleanup, "RUNNER_TIMED_OUT", [])
    except PoolContentionFault:
        result = ("unavailable", 3, "complete", "RUNNER_SLOT_BUSY", [])
    except Fault as error:
        result = ("unavailable", 3, "complete", error.code, [])
    except Exception:
        pass
    finally:
        with locked(state / "runner.lock"):
            try:
                _clear_job(job)
            except OSError:
                result = (result[0], result[1], "incomplete", *result[3:])
            _finish(job, *result, candidate=candidate)

"""Bounded, read-only projection of project state for the active tool profile."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from contextlib import contextmanager
from itertools import islice

from .profiles import PROFILES, visible
from .regression import compare

_RUN_ID = re.compile(r"[a-f0-9]{32}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
_ROUTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_DIR_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_SCAN_LIMIT = 256
_RECORD_LIMIT = 20
_FILE_LIMIT = 1 << 20
_BYTE_LIMIT = 8 << 20
_RUN_ACTIVE = ("queued", "running", "cancelling")
_OUTCOMES = ("passed", "failed", "error", "cancelled")
_SESSION_ACTIVE = ("starting", "running", "stopping")
_STAGES = ("sign", "upload", "beta", "publish")
_APPROVAL_TTL = 24 * 60 * 60

_FAILURES = frozenset("""
    AMBIGUOUS_TARGET APP_BUILD_FAILED APP_CRASHED APP_EXITED ASSERTION_FAILED
    BUILD_CLEANUP BUILD_FAILED BUILD_PRODUCT CAMERA_ERROR CAMERA_NOT_DELIVERED
    CAMERA_NOT_READY CANCELLED CAPABILITY_MISSING CLEANUP_FAILED DEVICE_BUSY
    DEVICE_UNAVAILABLE EXECUTION_ERROR INVALID_LOGIN_URL INVALID_SCENARIO
    INVALID_VARIANT LAUNCH_FAILED MEDIA_ERROR MISSING_CAPABILITY MISSING_PLUGIN
    MISSING_PROVIDER PROJECT_NOT_FOUND PROVIDER_BUILD_FAILED RUNTIME_MISSING
    SCENARIO_LOAD_ERROR SCENARIO_NAME_COLLISION SCENARIO_NOT_FOUND SIMULATOR_CLEANUP
    ENDPOINT_UNVERIFIED RESTART_PROCESS_RUNNING RESTART_CONTAINER_CHANGED
    SMOKE_CONFIG SMOKE_EXECUTION TARGET_NOT_FOUND TARGET_PID_CHANGED TIMELINE_WRITE
    UI_ASSERTION UI_BRIDGE_BUILD UI_ERROR UI_TIMEOUT UI_UNAVAILABLE WORKER_ERROR
    WORKER_LOST WORKER_START_FAILED
""".split())
_FIX_REASONS = frozenset("""
    REGRESSION_CLEARED REPLAYED INVALID_IDENTITY SCENARIO_CHANGED INVALID_ACCEPTANCE
    SPEC_CHANGED INVALID_PROVENANCE ENV_CHANGED INVALID_BASELINE INVALID_CURRENT
    INCOMPLETE_EVIDENCE EXECUTION_CHANGED RERUN_PASSED APP_UNCHANGED PARENT_NOT_COMPLETE
""".split())
_SCOPES = {item: item for item in """
    simulator device_install camera_plugin ui_bridge app_build physical_camera_sensor
    os_camera_permission_prompt physical_device_hardware physical_device
    offline_persistence release_build beta_install upgrade
""".split()} | {
    "Physical device behavior": "physical_device",
    "Backend and network behavior": "backend_and_network",
    "UI behavior outside the configured checks": "ui_outside_configured_checks",
}


@contextmanager
def _open(parent, name, flags):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path):
    # Open each component separately so renames and symlinks cannot redirect a read.
    fd = os.open(path.anchor, _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular(directory, name):
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.geteuid():
        raise ValueError("Unsafe state file")
    with _open(directory, name, _FILE_FLAGS) as fd:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)):
            raise ValueError("State file changed")
        yield fd, info


def _entries(directory, limit):
    with os.scandir(directory) as entries:
        return list(islice(entries, limit + 1))


def _lookup(parent, name, *, directory=False):
    try:
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)


def _identifier(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _mapping(value):
    return value if type(value) is dict else {}


def _action(kind, actor="agent"):
    return {"kind": kind, "actor": actor}


def _number(value, bound=2**53 - 1):
    return type(value) in (int, float) and 0 <= value <= bound and math.isfinite(value)


def _pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate state fields")
    return result


class _Budget:
    def __init__(self):
        self.remaining = _BYTE_LIMIT
        self.truncated = False

    def read(self, directory, name):
        with _regular(directory, name) as (fd, info):
            limit = min(self.remaining, _FILE_LIMIT)
            if info.st_size > limit or limit == 0:
                self.truncated = True
                raise ValueError("State byte limit")
            # A file that changes after fstat still cannot extend the read past its budget.
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(limit + 1)
        self.remaining = max(0, self.remaining - len(data))
        if len(data) > limit:
            self.truncated = True
            raise ValueError("State byte limit")
        record = json.loads(data, object_pairs_hook=_pairs)
        if type(record) is not dict:
            raise ValueError("Expected a state record")
        return info.st_mtime_ns, record


def _lock_status(directory, name):
    try:
        with _regular(directory, name) as (fd, _):
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "corrupt"
    return "idle"


def _failure(report):
    raw = _mapping(report.get("failure"))
    code = raw.get("code")
    code = code.upper() if type(code) is str and len(code) <= 80 else None
    result = {"code": code if code in _FAILURES else "UNKNOWN_FAILURE"}
    step = raw.get("step")
    if type(step) is int and 0 <= step <= 2**31 - 1:
        result["step"] = step
    index = raw.get("assertionIndex")
    assertions = report.get("assertions")
    if index is None and code in ("UI_ASSERTION", "ASSERTION_FAILED") and type(assertions) is list:
        index = next((i for i, assertion in enumerate(assertions, 1)
                      if _mapping(assertion).get("passed") is False), None)
    if type(index) is int and 1 <= index <= 2**31 - 1:
        result["assertionIndex"] = index
        if type(assertions) is list and 1 <= index <= len(assertions):
            ref = _mapping(assertions[index - 1]).get("assertionId")
            if _identifier(_DIGEST, ref):
                result["assertionId"] = ref
    return result


def _unverified(report):
    scopes = report.get("unverified")
    if type(scopes) is not list:
        return []
    return sorted({_SCOPES[item] for item in scopes if type(item) is str and item in _SCOPES})


def _run(directory, run_id, run, _now):
    params = _mapping(run.get("params"))
    scenario, state = params.get("scenario"), run.get("state")
    if run.get("runId") != run_id or not _identifier(_NAME, scenario):
        raise ValueError("Invalid run")
    item = {"runId": run_id, "scenario": scenario, "state": state}
    raw_report = run.get("report")
    if state in _RUN_ACTIVE and raw_report is None:
        lease = _lock_status(directory, "worker.lock")
        item["status"] = {"busy": "active", "corrupt": "corrupt"}.get(lease, "stale")
        item["nextAction"] = _action("inspect_run" if lease == "busy" else "inspect_interrupted_run")
        return item

    report = _mapping(raw_report)
    cleanup, exit_code = report.get("cleanup"), report.get("exitCode")
    if (state not in _OUTCOMES or report.get("outcome") != state or cleanup not in ("complete", "failed")
            or type(exit_code) is not int or not 0 <= exit_code <= 5
            or report.get("runId", run_id) != run_id or report.get("scenario", scenario) != scenario):
        raise ValueError("Invalid run report")
    verified = state == "passed" and exit_code == 0 and cleanup == "complete" and report.get("failure") is None
    item.update(outcome=state, status="complete", cleanup=cleanup, scenarioPassed=verified,
                unverified=_unverified(report))
    spec = _mapping(report.get("acceptance")).get("specDigest")
    if _identifier(_DIGEST, spec):
        item["specDigest"] = spec
    if state in ("failed", "error") or cleanup == "failed":
        item["failure"] = _failure(report)
        item["nextAction"] = _action("inspect_cleanup" if cleanup == "failed" else "inspect_failure")
    fix = _mapping(report.get("fixCheck"))
    parent, reason = report.get("parentRun"), fix.get("reason")
    if _identifier(_RUN_ID, parent) and parent != run_id:
        item["parentRun"] = parent
        cleared = (verified and report.get("runId") == run_id and report.get("scenario") == scenario
                   and params.get("parentRun", parent) == parent
                   and fix.get("regressionCleared") is True and reason == "REGRESSION_CLEARED")
        if fix:
            item["fixCheck"] = {"regressionCleared": cleared,
                                "reason": reason if type(reason) is str and reason in _FIX_REASONS
                                else "UNKNOWN_COMPARISON"}
    return item


def _session(directory, session_id, record, now):
    public = _mapping(record.get("session"))
    state, expires, cleanup = (public.get(key) for key in ("state", "expiresAt", "cleanup"))
    if (public.get("id") != session_id or state not in (*_SESSION_ACTIVE, "stopped", "error")
            or not _number(expires) or cleanup not in ("pending", "complete", "failed")):
        raise ValueError("Invalid session")
    item = {"sessionId": session_id, "state": state, "cleanup": cleanup, "expiresAt": expires}
    if state in _SESSION_ACTIVE:
        lease = _lock_status(directory, "worker.lock")
        if lease == "corrupt":
            item.update(status="corrupt", nextAction=_action("inspect_local_state"))
        elif expires <= now or lease != "busy":
            item.update(status="stale", nextAction=_action("inspect_interrupted_session"))
        else:
            item.update(status="active", nextAction=_action("inspect_session"))
    else:
        item["status"] = "complete"
        if cleanup == "failed":
            item["nextAction"] = _action("inspect_cleanup")
        elif state == "error":
            item["nextAction"] = _action("inspect_session")
    return item


def _runner(_directory, job_id, record, _now):
    if any(not _identifier(_ROUTE_ID, record.get(key)) for key in ("projectId", "profile")):
        raise ValueError("Invalid local runner route")
    return {"jobId": job_id, "status": "unknown", "nextAction": _action("inspect_runner_job")}


def _delivery(_directory, delivery_id, record, now):
    completed, approvals = record.get("completed"), record.get("approvals")
    if record.get("deliveryId") != delivery_id or type(completed) is not dict or type(approvals) is not dict:
        raise ValueError("Invalid delivery state")
    verified = _mapping(record.get("verification")).get("outcome") == "passed"
    stage = next((stage for stage in _STAGES if not _mapping(completed.get(stage))), None)
    item = {"deliveryId": delivery_id, "status": "complete" if stage is None and verified else "pending",
            "recordedVerification": "passed" if verified else "unverified"}
    if stage is None:
        if not verified:
            raise ValueError("Completed delivery lacks recorded verification")
        return item
    item["nextStage"] = stage
    approved = _mapping(approvals.get(stage)).get("approvedAt")
    candidate_ready = verified
    if stage == "sign" and record.get("mode") == "production":
        from .delivery import _candidate_current
        candidate_ready = _candidate_current(record, now=now)
        item["releaseEligible"] = candidate_ready
    if stage == "publish" and record.get("mode") == "production":
        from .delivery import _digest
        from .publish_proof import current
        if not current(record, now=now):
            item["nextAction"] = _action("verify_publish_evidence", "operator")
            return item
        if _mapping(approvals.get(stage)).get("digest") != _digest(record, stage, now=now):
            approved = None
    if not candidate_ready:
        item["nextAction"] = _action("verify_delivery")
    elif _number(approved) and approved <= now:
        expires = approved + _APPROVAL_TTL
        item["approvalStatus"] = "expired" if expires <= now else "recorded"
        item["nextAction"] = {**_action("review_delivery_status", "operator"), "expiresAt": expires}
    else:
        item["nextAction"] = _action("review_delivery_status", "operator")
    return item


def _pending_operation(directory, record, item):
    """Check local journal presence only. Never run a distributor to observe its state."""
    from .delivery import _operation_key
    stage = item.get("nextStage")
    if stage not in ("upload", "beta", "publish"):
        return
    try:
        name = _operation_key(record, stage) + ".json"
        with _open(directory, "operations", _DIR_FLAGS) as operations:
            if _lookup(operations, name):
                item["status"] = "reconcile"
                item["nextAction"] = _action("review_delivery_status", "operator")
    except FileNotFoundError:
        return
    except (KeyError, TypeError) as error:
        raise ValueError("Invalid delivery identity") from error


def _collect(directory, pattern, budget, project_record, now, *, route=False):
    entries = _entries(directory, _SCAN_LIMIT)
    if len(entries) > _SCAN_LIMIT:
        budget.truncated = True
    records, corrupt = [], False
    evidence = {}
    for entry in entries[:_SCAN_LIMIT]:
        if not budget.remaining:
            budget.truncated = True
            break
        name = entry.name
        key = name.removesuffix(".json") if route else name
        if (route and not name.endswith(".json")) or not pattern.fullmatch(key):
            continue
        try:
            if route:
                updated, record = budget.read(directory, name)
                item = project_record(directory, key, record, now)
            else:
                with _open(directory, name, _DIR_FLAGS) as child:
                    updated, record = budget.read(child, "state.json")
                    item = project_record(child, key, record, now)
            if project_record is _run:
                evidence[key] = record
            elif project_record is _delivery:
                _pending_operation(directory, record, item)
            records.append((updated, key, item))
        except (OSError, ValueError, RecursionError):
            corrupt = True
    # Never close a failure using a copied verdict, a missing parent or a
    # truncated historical record. Both inputs are covered by the same read budget.
    for _, key, item in records:
        check = item.get("fixCheck", {})
        if not check.get("regressionCleared"):
            continue
        child = evidence[key]
        parent = evidence.get(item["parentRun"], {})
        if (child.get("parentCompleteAtSubmit") is not True
                or child["params"].get("parentRun") != item["parentRun"]
                or not compare(parent.get("report"), child.get("report"))["regressionCleared"]):
            item["fixCheck"] = {"regressionCleared": False, "reason": "INCOMPLETE_EVIDENCE"}
            corrupt = True
    records.sort(reverse=True)
    return [item for _, _, item in records], corrupt


def _log(result, name, directory, budget, predicate, projection, now, *, lock=False, route=False):
    status = _lock_status(directory, ".lock") if lock else "idle"
    records, corrupt = _collect(directory, predicate, budget, projection, now, route=route)
    if any(item["status"] == "corrupt" for item in records):
        corrupt = True
    if status == "corrupt" or corrupt and status != "busy":
        status = "corrupt"
    if status in ("busy", "corrupt"):
        result["blockers"].append({"source": name, "status": status,
                                   "nextAction": _action("retry_state" if status == "busy"
                                                         else "inspect_local_state")})
    return records


def _source(result, root, name, budget, predicate, projection, now, **options):
    try:
        with _open(root, name, _DIR_FLAGS) as directory:
            return _log(result, name, directory, budget, predicate, projection, now, **options)
    except FileNotFoundError:
        return []
    except OSError:
        result["blockers"].append({"source": name, "status": "corrupt",
                                   "nextAction": _action("inspect_local_state")})
        return []


def _project_shape(directory, budget, profile):
    """Discover target presence and obvious ambiguity without running external tools."""
    ios = visible(profile, "apploop_build")
    android = visible(profile, "apploop_android_build")
    if not (ios or android):
        return "unknown"

    android_target = android and any(_lookup(directory, filename) for filename in (
        "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
        "AndroidManifest.xml",
    ))
    if not ios:
        return "configured" if android_target else "missing"

    pending = _SCAN_LIMIT

    def inspect(fd, depth):
        nonlocal pending
        entries = _entries(fd, pending)
        if len(entries) > pending:
            budget.truncated = True
        entries = entries[:pending]
        pending -= len(entries)
        targets = 0
        for entry in entries:
            name = entry.name
            if (name.startswith(".") or name in ("build", "DerivedData", "node_modules")
                    or not entry.is_dir(follow_symlinks=False)):
                continue
            try:
                with _open(fd, name, _DIR_FLAGS) as child:
                    if name.endswith((".xcodeproj", ".xcworkspace")):
                        targets += 1
                        try:
                            with _open(child, "xcshareddata", _DIR_FLAGS) as shared:
                                with _open(shared, "xcschemes", _DIR_FLAGS) as schemes:
                                    choices = _entries(schemes, _SCAN_LIMIT)
                                    budget.truncated |= len(choices) > _SCAN_LIMIT
                                    if sum(choice.name.endswith(".xcscheme") and
                                           choice.is_file(follow_symlinks=False) for choice in choices) > 1:
                                        return 2
                        except FileNotFoundError:
                            pass
                    elif depth and pending:
                        targets += inspect(child, depth - 1)
                    else:
                        budget.truncated = True
                    if targets >= 2:
                        return targets
            except FileNotFoundError:
                continue
        return targets

    targets = inspect(directory, 3)
    if targets >= 2 or targets == 1 and android_target:
        return "selection_required"
    if targets == 1 or android_target:
        return "configured"
    return "missing"


def _limited(items, budget):
    budget.truncated |= len(items) > _RECORD_LIMIT
    return items[:_RECORD_LIMIT]


def project_state(project: Path, home: Path, profile: str) -> dict:
    """Read visible local records without invoking any control or provider operation."""
    if profile not in PROFILES:
        raise ValueError("Unknown tool profile")
    project = Path(os.path.abspath(project.expanduser()))
    home = Path(os.path.abspath(home.expanduser()))
    project_key = hashlib.sha256(os.fsencode(project)).hexdigest()
    budget = _Budget()
    result = {"scope": "tool_only", "readiness": {"develop": "unknown"},
              "active": [], "recent": [], "open": [], "blockers": [], "unverified": []}
    shape, project_opened = "missing", False
    try:
        with _directory(project) as project_directory:
            project_opened = True
            shape = _project_shape(project_directory, budget, profile)
    except FileNotFoundError:
        pass
    except OSError:
        shape = "unknown"
        result["blockers"].append({"source": "project", "status": "corrupt",
                                   "nextAction": _action("inspect_project")})

    runs = []
    sources = {
        "sessions": ("apploop_session_status", "sessions", _RUN_ID, _session),
        "runnerJobs": ("apploop_runner_status", "runner-routes", _RUN_ID, _runner),
        "deliveries": ("apploop_delivery_status", "delivery", _DIGEST, _delivery),
    }
    sources = {key: values[1:] for key, values in sources.items() if visible(profile, values[0])}
    result.update({key: [] for key in sources})
    if project_opened:
        now = time.time()
        try:
            with _directory(home / project_key) as root:
                if visible(profile, "apploop_run_report"):
                    runs = _log(result, "runs", root, budget, _RUN_ID, _run, now, lock=True)
                for key, (name, pattern, projection) in sources.items():
                    route = projection is _runner
                    records = _source(result, root, name, budget, pattern, projection, now,
                                      route=route, lock=not route)
                    result[key] = _limited(records, budget)
        except FileNotFoundError:
            pass
        except OSError:
            result["blockers"].append({"source": "local_state", "status": "corrupt",
                                       "nextAction": _action("inspect_local_state")})

    cleared = {(item["parentRun"], item["scenario"]) for item in runs
               if item.get("fixCheck", {}).get("regressionCleared")}
    active = [item for item in runs if item["state"] in _RUN_ACTIVE]
    recent = [item for item in runs if item["state"] in _OUTCOMES]
    open_runs = [item for item in recent if "failure" in item and
                 (item["runId"], item["scenario"]) not in cleared]
    result["open"] = _limited(open_runs, budget)
    result["active"] = _limited(active, budget)
    result["recent"] = _limited(recent, budget)

    if project_opened and project == Path(__file__).parent.parent / "examples" / "scan-login":
        result["scope"] = "sample"
    elif shape in ("configured", "selection_required") or any(
        result.get(source) for source in ("sessions", "deliveries", "runnerJobs")
    ):
        result["scope"] = "project"
    elif runs and all(item["scenario"] in ("offline-check", "scan-login", "scan-blank", "scan-success")
                      for item in runs):
        result["scope"] = "sample"
    elif runs:
        result["scope"] = "project"
    result["readiness"]["develop"] = {"configured": "configured", "selection_required": "selection_required",
                                      "missing": "unconfigured"}.get(shape, "unknown")
    if visible(profile, "apploop_run_report"):
        result["readiness"]["simulator"] = "unverified"

    unverified = {"physical_device", "offline_persistence", "release_build", "beta_install", "upgrade"}
    for item in (*open_runs, *result["recent"]):
        unverified.update(item["unverified"])
    result["unverified"] = sorted(unverified)

    if result["open"]:
        result["nextAction"] = result["open"][0]["nextAction"]
    elif result["blockers"]:
        result["nextAction"] = result["blockers"][0]["nextAction"]
    elif active:
        result["nextAction"] = active[0]["nextAction"]
    elif shape == "selection_required":
        result["nextAction"] = _action("select_target")
    elif shape == "missing" and not budget.truncated:
        result["nextAction"] = _action("initialize_project")
    elif budget.truncated:
        result["nextAction"] = _action("inspect_local_state")
    else:
        next_item = next((item for source in ("sessions", "runnerJobs", "deliveries")
                          for item in result.get(source, ()) if "nextAction" in item), None)
        result["nextAction"] = next_item["nextAction"] if next_item else _action("verify_remaining")
    if project_opened and visible(profile, "apploop_review_list") and (home / project_key / "reviews").exists():
        from . import review
        from .extension_api import Fault
        try:
            cards, more = review.inbox(home / project_key, profile)
            if cards:
                result["reviewInbox"] = cards
                budget.truncated |= more
        except (Fault, OSError, ValueError, KeyError):
            result["blockers"].append({"source": "reviews", "status": "unavailable",
                                       "nextAction": _action("inspect_local_state")})
    result["truncated"] = budget.truncated
    return result

"""Read-only eligibility checks for a walkthrough card anchored to an iOS smoke case."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

from . import acceptance, provenance, regression, reports, runner, smoke
from .core import Engine
from .extension_api import Fault
from .project_state import _Budget, _directory, _pairs, _regular


_RUN = re.compile(r"[a-f0-9]{32}")
_CARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_BUNDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")
_RUNTIME = re.compile(r"com\.apple\.CoreSimulator\.SimRuntime\.iOS-[0-9-]+")
_DEVICE = re.compile(r"com\.apple\.CoreSimulator\.SimDeviceType\.(iPhone|iPad)[A-Za-z0-9.-]*")
_TIMELINE = "timeline.jsonl"
_TIMELINE_LIMIT = 64 * 1024
_ENVIRONMENT = ("envFingerprint", "runtime", "deviceType")


class _Ineligible(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Ineligible(reason)


def _match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _timestamp(value):
    return type(value) is int and 0 < value < 2**53


def _scenario(project, name):
    if not isinstance(name, str) or not smoke._is_custom(name):
        raise Fault("UNSUPPORTED_SCENARIO", "Select a named project iOS smoke scenario.", 2)
    try:
        if not any(row["name"] == name for row in runner.list_scenarios(project)):
            raise ValueError("Unlisted scenario")
        config, steps, screenshot, driver = smoke._scenario(project, name)
        spec = acceptance.smoke_spec(project, config, steps, driver, smoke.allow_fallback(steps, driver))
        path = (project / config["path"]).resolve().relative_to(project).as_posix()
        if not path.isprintable() or len(path) > 512:
            raise ValueError("Unsupported project path")
    except (OSError, ValueError, RuntimeError):
        raise Fault("INVALID_SCENARIO", "The project iOS smoke scenario is missing or invalid.", 2) from None
    description = {"version": spec["version"], "name": name, "specDigest": spec["specDigest"],
                   "app": {"path": path, "scheme": config["scheme"]}, "stepCount": len(steps),
                   "driverPolicy": spec["driverPolicy"], "allowScreenshot": screenshot}
    return description, spec, reports.redact(config), [action for action, _ in steps]


def describe(project: Path, name: str) -> dict:
    """Describe a configured project smoke case without UI identifiers or step operands."""
    return _scenario(Path(project).resolve(), name)[0]


def _measured(value):
    return (type(value.get("version")) is int and value["version"] == 1
            and value.get("status") == "measured" and value.get("configuration") == "Debug-iphonesimulator"
            and value.get("dataBaseline") == "disposable-empty"
            and all(_match(acceptance.DIGEST, value.get(key)) for key in ("sourceDigest", "appDigest", "envFingerprint"))
            and _match(_RUNTIME, value.get("runtime")) and _match(_DEVICE, value.get("deviceType")))


def _state(path, missing):
    try:
        with _directory(path) as directory:
            return _Budget().read(directory, "state.json")
    except FileNotFoundError:
        raise _Ineligible(missing) from None


def _card(engine, card):
    _require(isinstance(card, dict) and _match(_CARD, card.get("cardId")), "INVALID_CARD")
    selected = _mapping(card.get("scenario"))
    try:
        scenario = _scenario(engine.project, selected.get("name"))
    except Fault:
        raise _Ineligible("SCENARIO_CHANGED") from None
    _require(type(selected.get("version")) is int and type(selected.get("stepCount")) is int
             and type(selected.get("allowScreenshot")) is bool and selected == scenario[0], "SCENARIO_CHANGED")
    device = _mapping(card.get("device"))
    session_id, model, bundle = (device.get(key) for key in ("sessionId", "model", "bundleId"))
    _require(device.get("platform") == "ios" and _match(_RUN, session_id) and _match(_BUNDLE, bundle)
             and model in ("iphone", "ipad"), "INVALID_DEVICE")
    _require(device.get("app") == selected["app"], "TARGET_CHANGED")
    original = _mapping(card.get("build"))
    _require(_measured(original), "ORIGINAL_BUILD_UNAVAILABLE")
    _require(card.get("captureSourceDigest") == original["sourceDigest"], "ORIGINAL_BUILD_MISMATCH")
    _require(_DEVICE.fullmatch(original["deviceType"]).group(1).lower() == model, "ENV_CHANGED")
    created = card.get("createdAt")
    captured = _mapping(card.get("frame")).get("capturedAt")
    _require(_timestamp(created) and _timestamp(captured) and captured <= created <= time.time_ns() // 1_000_000,
             "INVALID_CAPTURE_TIME")
    _, stored = _state(engine.root / "sessions" / session_id, "SESSION_NOT_FOUND")
    session = _mapping(stored.get("session"))
    _require(session.get("id") == session_id and session.get("demo") is False
             and session.get("model") == model and session.get("bundleId") == bundle
             and session.get("app") == selected["app"], "TARGET_CHANGED")
    _require(session.get("provenance") == original, "ORIGINAL_BUILD_MISMATCH")
    opened, expires = session.get("createdAt"), session.get("expiresAt")
    _require(type(opened) in (int, float) and type(expires) in (int, float)
             and 0 < opened <= captured / 1000 <= expires < 2**43, "INVALID_CAPTURE_TIME")
    return scenario


def _timeline(path, report, actions, screenshot):
    artifacts = report.get("artifacts")
    _require(isinstance(artifacts, list) and len(artifacts) <= 16, "INVALID_ARTIFACT")
    indexed = [item for item in artifacts if _mapping(item).get("id") == _TIMELINE]
    _require(len(indexed) == 1, "INVALID_ARTIFACT")
    size = indexed[0].get("size")
    _require(type(size) is int and 0 < size <= _TIMELINE_LIMIT, "INVALID_ARTIFACT")
    with _directory(path / "work" / "artifacts") as directory, _regular(directory, _TIMELINE) as (fd, info):
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(_TIMELINE_LIMIT + 1)
    started, finished = report["startedAt"], report["finishedAt"]
    _require(info.st_size == len(raw) == size and started <= info.st_mtime_ns // 1_000_000 <= finished
             and sha256(raw).hexdigest() == report.get("timelineDigest"), "INVALID_ARTIFACT")
    events = [json.loads(line, object_pairs_hook=_pairs) for line in raw.splitlines()]
    _require(0 < len(events) <= 110 and all(isinstance(event, dict) for event in events), "INVALID_ARTIFACT")
    expected = [(phase, 0) for phase in ("building", "booting", "installing", "launching")]
    results = report["assertions"]
    explicit_xcui = report["acceptance"]["driverPolicy"] == "xcuitest"
    if explicit_xcui:
        expected.append(("attaching_xcuitest", 0))
    expected.append(("waiting_for_ui", 0))
    if not explicit_xcui and results[0]["driver"] == "xcuitest":
        expected.append(("attaching_xcuitest", 0))
    last = len(results) - 1
    for step, action in enumerate(actions[:last], 1):
        expected.append((action, step))
        if results[step]["driver"] != results[step - 1]["driver"]:
            expected.append(("attaching_xcuitest", step))
    if screenshot:
        expected.append(("screenshot", last))
    expected.append((report["outcome"], last))
    observed = [(event.get("phase"), event.get("step")) for event in events]
    elapsed = [event.get("elapsedMs") for event in events]
    _require(observed == expected and all(type(event.get("step")) is int for event in events)
             and all(type(ms) is int and 0 <= ms <= finished - started + 1 for ms in elapsed)
             and elapsed == sorted(elapsed), "INVALID_ARTIFACT")
    terminal = events[-1]
    failure = _mapping(report.get("failure"))
    _require(terminal.get("phase") == report["outcome"] and terminal.get("failureCode") == failure.get("code")
             and terminal.get("evidence") == smoke.timeline_evidence(report), "INVALID_ARTIFACT")


def _run(engine, card, scenario, run_id):
    _require(_match(_RUN, run_id), "RUN_NOT_FOUND")
    description, spec, inputs, actions = scenario
    path = engine.root / run_id
    updated, stored = _state(path, "RUN_NOT_FOUND")
    report, params = (_mapping(stored.get(key)) for key in ("report", "params"))
    _require(bool(report), "RUN_INCOMPLETE")
    request = params.get("requestId")
    _require(stored.get("runId") == report.get("runId") == run_id
             and stored.get("state") == report.get("outcome") in ("failed", "passed")
             and params.get("scenario") == report.get("scenario") == description["name"]
             and params.get("variant") == report.get("variant") == "fixed"
             and isinstance(request, str) and 0 < len(request) <= 256 and request.strip() == request
             and request == report.get("requestId") and params.get("parentRun") == report.get("parentRun")
             and type(params.get("fresh")) is bool and params["fresh"] is report.get("fresh")
             and report.get("replayed", False) is False, "INVALID_RUN")
    _require(acceptance.valid_evidence(report) and report["acceptance"] == spec and report["assertions"],
             "INCOMPLETE_EVIDENCE")
    measured = _mapping(report.get("provenance"))
    _require(_measured(measured), "INVALID_PROVENANCE")
    _require(all(measured[key] == card["build"][key] for key in _ENVIRONMENT), "ENV_CHANGED")
    reported_inputs = _mapping(report.get("inputs"))
    _require(all(reported_inputs.get(key) == inputs[key] for key in ("path", "scheme"))
             and reported_inputs.get("bundleId") == card["device"]["bundleId"]
             and reported_inputs.get("allowScreenshot") is description["allowScreenshot"], "TARGET_CHANGED")
    _require(reported_inputs.get("driver") == report["assertions"][-1]["driver"], "INCOMPLETE_EVIDENCE")
    started, finished = (report.get(key) for key in ("startedAt", "finishedAt"))
    _require(_timestamp(started) and _timestamp(finished) and started <= finished <= updated // 1_000_000,
             "INVALID_RUN_TIME")
    try:
        _timeline(path, report, actions, description["allowScreenshot"])
    except (OSError, ValueError, RecursionError):
        raise _Ineligible("INVALID_ARTIFACT") from None
    return stored, report


def _result(run_id, reason, *, eligible=False, **summary):
    return {"runId": run_id if _match(_RUN, run_id) else None, "eligible": eligible, "reason": reason, **summary}


def _baseline(engine, card, scenario, run_id):
    _, report = _run(engine, card, scenario, run_id)
    failure, results = _mapping(report.get("failure")), report["assertions"]
    step = failure.get("step")
    _require(report["outcome"] == "failed" and report.get("cleanup") == "complete"
             and type(report.get("exitCode")) is int and report["exitCode"] == 1
             and failure.get("code") in ("ui_assertion", "UI_ASSERTION")
             and type(step) is int and 0 < step == len(results) - 1 and results[-1]["passed"] is False,
             "INVALID_BASELINE")
    _require(report["provenance"]["sourceDigest"] == card["build"]["sourceDigest"], "ORIGINAL_BUILD_MISMATCH")
    commitment = [engine.project_id, card["cardId"], card["createdAt"], card["frame"]["capturedAt"],
                  card["device"]["sessionId"], report]
    digest = sha256(json.dumps(commitment, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return _result(run_id, "BASELINE_BOUND", eligible=True, proofDigest=digest,
                   assertionId=results[-1]["assertionId"], step=step), report


def bind(project: Path, card: dict, run_id: str) -> dict:
    """Bind a failed assertion on the card's original case and measured source."""
    try:
        engine = Engine(project)
        return _baseline(engine, card, _card(engine, card), run_id)[0]
    except _Ineligible as error:
        return _result(run_id, str(error))
    except (OSError, ValueError, RuntimeError):
        return _result(run_id, "INVALID_EVIDENCE")


def check(project: Path, card: dict, run_id: str) -> dict:
    """Check eligibility for human confirmation using the linked, fresh passing run."""
    try:
        engine = Engine(project)
        scenario = _card(engine, card)
        saved = _mapping(card.get("baseline"))
        _require(saved.get("eligible") is True and _match(_RUN, saved.get("runId")), "BASELINE_REQUIRED")
        baseline, parent = _baseline(engine, card, scenario, saved["runId"])
        _require(baseline == saved, "BASELINE_CHANGED")
        stored, current = _run(engine, card, scenario, run_id)
        _require(stored.get("parentCompleteAtSubmit") is True, "PARENT_NOT_COMPLETE")
        _require(current["startedAt"] > max(card["createdAt"], parent["finishedAt"]), "STALE_RUN")
        comparison = regression.compare(parent, current)
        _require(comparison["regressionCleared"], comparison["reason"])
        _require(current.get("fixCheck") == comparison, "INCOMPLETE_EVIDENCE")
        source = provenance.tree_digest(engine.project, source=True, cancelled=lambda: False)
        _require(source == current["provenance"]["sourceDigest"], "STALE_SOURCE")
        return _result(run_id, "REGRESSION_CLEARED", eligible=True, baselineRunId=saved["runId"],
                       specDigest=scenario[0]["specDigest"], assertionId=baseline["assertionId"], step=baseline["step"])
    except _Ineligible as error:
        return _result(run_id, str(error))
    except (OSError, ValueError, RuntimeError):
        return _result(run_id, "INVALID_EVIDENCE")

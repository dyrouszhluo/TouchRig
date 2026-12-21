"""Versioned iOS smoke acceptance commitments from validated scenario inputs."""

from hashlib import sha256
import json
import re


VERSION = 1
DIGEST = re.compile(r"[0-9a-f]{64}")
FALLBACK = "in-process-with-xcuitest-fallback"
DRIVERS = ("in-process", "xcuitest")


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256(canonical.encode("ascii")).hexdigest()


def _spec_digest(semantics, count, policy):
    return _digest(["apploop-smoke-spec", VERSION, semantics, count, policy])


def smoke_spec(project, app, steps, driver, allow_fallback):
    """Summarize the specification without exporting app metadata or UI targets."""
    container = (project / app["path"]).resolve().relative_to(project.resolve())
    semantics = _digest({
        "kind": "ios-smoke",
        "app": {"path": container.as_posix(), "scheme": app["scheme"]},
        "steps": steps,
    })
    policy = "xcuitest" if driver == "xcuitest" else "in-process"
    if allow_fallback:
        policy = FALLBACK
    count = len(steps) + 1  # The foreground snapshot and one result per configured action.
    return {
        "version": VERSION,
        "specDigest": _spec_digest(semantics, count, policy),
        "semanticsDigest": semantics,
        "expectedAssertions": count,
        "driverPolicy": policy,
    }


def assertion_id(spec_digest, step):
    return _digest(["apploop-smoke-assertion", VERSION, spec_digest, step])


def valid_evidence(report):
    """Check the commitment and the ordered results recorded before execution stopped."""
    if not isinstance(report, dict):
        return False
    spec = report.get("acceptance")
    results = report.get("assertions")
    outcome = report.get("outcome")
    if not isinstance(spec, dict) or not isinstance(results, list):
        return False
    digest = spec.get("specDigest")
    semantics = spec.get("semanticsDigest")
    count = spec.get("expectedAssertions")
    policy = spec.get("driverPolicy")
    if (type(spec.get("version")) is not int or spec["version"] != VERSION
            or not isinstance(semantics, str) or not DIGEST.fullmatch(semantics)
            or type(count) is not int or not 1 <= count <= 101 or len(results) > count
            or policy not in (*DRIVERS, FALLBACK)
            or digest != _spec_digest(semantics, count, policy)
            or outcome not in ("passed", "failed", "error", "cancelled")):
        return False
    if outcome == "passed" and len(results) != count:
        return False
    previous_driver = None
    for step, result in enumerate(results):
        if not isinstance(result, dict):
            return False
        driver = result.get("driver")
        passed = result.get("passed")
        if (type(result.get("step")) is not int or result["step"] != step
                or result.get("assertionId") != assertion_id(digest, step)
                or driver not in DRIVERS
                or (policy != FALLBACK and driver != policy)
                or (previous_driver == "xcuitest" and driver != previous_driver)
                or type(passed) is not bool
                or (not passed and (step != len(results) - 1 or outcome == "passed"))):
            return False
        previous_driver = driver
    return True

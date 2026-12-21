"""Compare two locally recorded simulator runs. This does not establish cause or release quality."""

import re

from .acceptance import DIGEST, valid_evidence

_RUN = re.compile(r"[0-9a-f]{32}")


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _identity(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.strip() == value


def _provenance(report):
    p = report.get("provenance")
    if (not isinstance(p, dict) or type(p.get("version")) is not int or p["version"] != 1
            or p.get("status") != "measured" or p.get("configuration") != "Debug-iphonesimulator"
            or p.get("dataBaseline") != "disposable-empty"):
        return None
    keys = ("sourceDigest", "appDigest", "envFingerprint")
    if not all(_matches(DIGEST, p.get(k)) for k in keys):
        return None
    return tuple(p[k] for k in keys)


def verdict(reason, *, cleared=False, flaky=False):
    return {"regressionCleared": cleared, "reason": reason, "suspectedFlaky": flaky}


def compare(parent: dict, current: dict, *, replayed: bool = False) -> dict:
    """Check a complete UI failure, an equivalent fresh execution and a material change."""
    if replayed is not False:
        return verdict("REPLAYED")
    if not isinstance(parent, dict) or not isinstance(current, dict):
        return verdict("INVALID_IDENTITY")
    if parent.get("replayed", False) is not False or current.get("replayed", False) is not False:
        return verdict("REPLAYED")
    if (not _matches(_RUN, parent.get("runId")) or not _matches(_RUN, current.get("runId"))
            or parent["runId"] == current["runId"] or current.get("parentRun") != parent["runId"]
            or not _identity(parent.get("requestId")) or not _identity(current.get("requestId"))
            or parent["requestId"] == current["requestId"] or current.get("fresh") is not True
            or not _identity(parent.get("variant")) or parent.get("variant") != current.get("variant")):
        return verdict("INVALID_IDENTITY")
    if not _identity(parent.get("scenario")) or parent.get("scenario") != current.get("scenario"):
        return verdict("SCENARIO_CHANGED")
    if not valid_evidence(parent) or not valid_evidence(current):
        return verdict("INCOMPLETE_EVIDENCE")
    if parent["acceptance"]["specDigest"] != current["acceptance"]["specDigest"]:
        return verdict("SPEC_CHANGED")
    p, q = _provenance(parent), _provenance(current)
    if p is None or q is None:
        return verdict("INVALID_PROVENANCE")
    if p[2] != q[2]:
        return verdict("ENV_CHANGED")
    failure = parent.get("failure")
    old = parent["assertions"]
    if (parent["outcome"] != "failed" or type(parent.get("exitCode")) is not int
            or parent["exitCode"] != 1 or parent.get("cleanup") != "complete"
            or not isinstance(failure, dict) or failure.get("code") not in ("ui_assertion", "UI_ASSERTION")
            or type(failure.get("step")) is not int or failure["step"] < 1
            or failure["step"] != len(old) - 1 or old[-1]["passed"] is not False):
        return verdict("INVALID_BASELINE")
    if (current["outcome"] != "passed" or type(current.get("exitCode")) is not int
            or current["exitCode"] != 0 or current.get("cleanup") != "complete"
            or "failure" not in current or current["failure"] is not None):
        return verdict("INVALID_CURRENT")
    # valid_evidence already checked every ID, step and driver transition, including
    # the new suffix after the old failure. Compare the shared execution prefix.
    if any(a["driver"] != b["driver"] for a, b in zip(old, current["assertions"])):
        return verdict("EXECUTION_CHANGED")
    if p[0] == q[0]:
        return verdict("RERUN_PASSED", flaky=True)
    if p[1] == q[1]:
        return verdict("APP_UNCHANGED")
    return verdict("REGRESSION_CLEARED", cleared=True)

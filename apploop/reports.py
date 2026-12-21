"""Sanitized reporting, recursive redaction, JUnit XML, and event logging."""

from __future__ import annotations

import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Mapping, Sequence

EXIT_CODE_TYPES: dict[int, str] = {
    0: "passed",
    1: "assertion",
    2: "config",
    3: "capability",
    4: "execution",
    5: "cancelled",
}

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)^(?:.*[_-])?(?:password|passwd|pwd|secret|token|api[_-]?key|"
    r"authorization|auth[_-]?header|credential|private[_-]?key|cookie|"
    r"(?:login|auth|verification|scan|one[_-]?time)[_-]?code|otp|"
    r"session[_-]?key|access[_-]?key)(?:[_-].*)?$"
)

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private keys
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
            r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_KEY]",
    ),
    # Authorization headers (Bearer/Basic/Token/Digest or raw value)
    (
        re.compile(
            r"(?i)(\bauthorization\s*[:=]\s*(?:(?:bearer|basic|token|digest)\s+)?)"
            r"([^\s\"',;\r\n]+)"
        ),
        r"\1[REDACTED]",
    ),
    # Standalone Bearer / Basic credentials
    (
        re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{8,})"),
        r"\1 [REDACTED]",
    ),
    # URL userinfo credentials: scheme://user:pass@host
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+:[^/\s@]+)@"),
        r"\1[REDACTED]@",
    ),
    # JWTs
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
        ),
        "[REDACTED_JWT]",
    ),
    # Common provider secret prefixes
    (
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|xox[baprs]|AIza|AKIA|ASIA)"
            r"[A-Za-z0-9_-]{12,}\b"
        ),
        "[REDACTED_SECRET]",
    ),
    (
        re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{12,}\b"),
        "[REDACTED_SECRET]",
    ),
    # Inline key=value / key: value secrets
    (
        re.compile(
            r"(?i)(\b(?:password|passwd|pwd|secret|client[_-]?secret|api[_-]?key|"
            r"access[_-]?token|refresh[_-]?token|auth[_-]?token|private[_-]?key|"
            r"session[_-]?token|credential|token)\b\s*[:=]\s*[\"']?)"
            r"([^\s\"',;}\]\r\n]+)([\"']?)"
        ),
        r"\1[REDACTED]\3",
    ),
    # Account emails
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    # Private home / temp paths (preserve trailing project-relative paths & line info)
    (
        re.compile(r"/Users/[^/\s:\"'<>|,)\]]+"),
        "/Users/[REDACTED]",
    ),
    (
        re.compile(r"/home/[^/\s:\"'<>|,)\]]+"),
        "/home/[REDACTED]",
    ),
    (
        re.compile(r"[A-Za-z]:\\Users\\[^\\\s:\"'<>|,)\]]+"),
        r"C:\\Users\\[REDACTED]",
    ),
    (
        re.compile(r"(?:/private)?/var/folders/[^/\s:\"'<>|,)\]]+/[^/\s:\"'<>|,)\]]+"),
        "[REDACTED_TMP]",
    ),
)

# XML 1.0 illegal characters (control chars except \t \n \r, surrogates, FFFE/FFFF)
_XML_ILLEGAL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]"
)


def _redact_str(text: str) -> str:
    result = text
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact(value: Any) -> Any:
    """Recursively redact sensitive data while preserving container and scalar types."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_str(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item) for item in value)
    if isinstance(value, set):
        return {redact(item) for item in value}
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            rk = _redact_str(k) if isinstance(k, str) else k
            # A login/verification code is private. Retain symbolic failure
            # codes in the diagnostic envelope and integer HTTP status codes.
            private_code = (isinstance(k, str) and k.lower() == "code" and isinstance(v, str)
                            and not ("message" in value and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", v)))
            if private_code or (isinstance(k, str) and _SENSITIVE_KEY_RE.match(k)):
                if isinstance(v, str):
                    out[rk] = "[REDACTED]" if v else ""
                elif isinstance(v, (Mapping, list, tuple, set)):
                    out[rk] = redact(v)
                else:
                    out[rk] = v
            else:
                out[rk] = redact(v)
        return out
    return value


def _xml_safe(value: Any) -> str:
    text = str(value) if value is not None else ""
    return _XML_ILLEGAL_RE.sub("", text)


def _infer_outcome(report: Mapping[str, Any], exit_code: int) -> str:
    outcome = report.get("outcome")
    if isinstance(outcome, str) and outcome in {"passed", "failed", "cancelled", "error"}:
        return outcome
    if exit_code == 0:
        return "passed"
    if exit_code == 1:
        return "failed"
    if exit_code == 5:
        return "cancelled"
    return "error"


def _infer_exit_code(report: Mapping[str, Any]) -> int:
    raw = report.get("exitCode")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    outcome = report.get("outcome")
    if outcome == "passed":
        return 0
    if outcome == "failed":
        return 1
    if outcome == "cancelled":
        return 5
    return 4


def junit(report: Mapping[str, Any]) -> str:
    """Render a sanitized JUnit XML string from an AppLoop report dict."""
    clean: Mapping[str, Any] = redact(dict(report)) if isinstance(report, Mapping) else {}
    scenario = _xml_safe(clean.get("scenario") or "unknown")
    exit_code = _infer_exit_code(clean)
    outcome = _infer_outcome(clean, exit_code)
    cleanup = _xml_safe(clean.get("cleanup") or "unknown")
    failure = clean.get("failure") if isinstance(clean.get("failure"), Mapping) else None
    assertions = clean.get("assertions") if isinstance(clean.get("assertions"), list) else []

    classname = f"apploop.{scenario}"
    testcases: list[ET.Element] = []
    failures_count = 0
    errors_count = 0
    skipped_count = 0

    for idx, item in enumerate(assertions):
        if not isinstance(item, Mapping):
            continue
        name = _xml_safe(item.get("name") or f"assertion-{idx + 1}")
        passed = bool(item.get("passed"))
        message = _xml_safe(item.get("message") or "")
        tc = ET.Element("testcase", {"classname": classname, "name": name})
        if not passed:
            failures_count += 1
            fail_el = ET.SubElement(
                tc,
                "failure",
                {"type": "assertion", "message": message or "assertion failed"},
            )
            if message:
                fail_el.text = message
        testcases.append(tc)

    fail_code = _xml_safe(failure.get("code")) if failure and failure.get("code") else ""
    fail_msg = _xml_safe(failure.get("message")) if failure and failure.get("message") else ""
    fail_step = failure.get("step") if failure else None
    exit_type = EXIT_CODE_TYPES.get(exit_code, "error")

    detail_parts = [f"outcome={outcome}", f"exitCode={exit_code}", f"cleanup={cleanup}"]
    if fail_code:
        detail_parts.append(f"code={fail_code}")
    if fail_step is not None:
        detail_parts.append(f"step={_xml_safe(fail_step)}")
    if fail_msg:
        detail_parts.append(fail_msg)
    detail_text = "; ".join(detail_parts)

    if clean.get("fixRequired") is True and exit_code == 1:
        failures_count += 1
        tc = ET.Element("testcase", {"classname": classname, "name": "regression verification"})
        check = clean.get("fixCheck") or {}
        ET.SubElement(tc, "failure", {"type": "regression", "message": _xml_safe(check.get("reason", "UNVERIFIED"))})
        testcases.append(tc)
    if outcome == "cancelled" or exit_code == 5:
        skipped_count += 1
        tc = ET.Element("testcase", {"classname": classname, "name": f"{scenario}:cancelled"})
        skip_el = ET.SubElement(
            tc,
            "skipped",
            {"type": "cancelled", "message": fail_msg or "run cancelled"},
        )
        skip_el.text = detail_text
        testcases.append(tc)
    elif outcome == "error" or exit_code in {2, 3, 4} or cleanup == "failed":
        errors_count += 1
        err_type = fail_code or exit_type
        tc = ET.Element("testcase", {"classname": classname, "name": f"{scenario}:error"})
        err_el = ET.SubElement(
            tc,
            "error",
            {"type": err_type, "message": fail_msg or f"{err_type} error"},
        )
        err_el.text = detail_text
        testcases.append(tc)
    elif outcome == "failed" and failures_count == 0:
        failures_count += 1
        tc = ET.Element("testcase", {"classname": classname, "name": scenario})
        fail_el = ET.SubElement(
            tc,
            "failure",
            {"type": fail_code or "assertion", "message": fail_msg or "scenario failed"},
        )
        fail_el.text = detail_text
        testcases.append(tc)
    elif not testcases:
        testcases.append(ET.Element("testcase", {"classname": classname, "name": scenario}))

    suite = ET.Element(
        "testsuite",
        {
            "name": scenario,
            "tests": str(len(testcases)),
            "failures": str(failures_count),
            "errors": str(errors_count),
            "skipped": str(skipped_count),
        },
    )
    props = ET.SubElement(suite, "properties")
    prop_items: list[tuple[str, str]] = [
        ("outcome", outcome),
        ("exitCode", str(exit_code)),
        ("cleanup", cleanup),
    ]
    if clean.get("runId") is not None:
        prop_items.append(("runId", _xml_safe(clean.get("runId"))))
    for k, v in prop_items:
        ET.SubElement(props, "property", {"name": k, "value": v})

    for tc in testcases:
        suite.append(tc)

    xml_body = ET.tostring(suite, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body


def write_events(path: Path, events: Sequence[Mapping[str, Any]]) -> None:
    """Atomically write redacted events as JSON lines to path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(redact(dict(ev)), ensure_ascii=False, sort_keys=True)
        for ev in events
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    fd, tmp_name = tempfile.mkstemp(prefix=".events.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

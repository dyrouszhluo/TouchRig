"""Explicit, CLI-only exchange of UI failure facts between local Git worktrees.

Inspection never registers the foreign run or grants access to its state.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from . import acceptance, provenance, smoke
from .delivery_support import clean_commit, git
from .extension_api import Fault
from .project_state import _Budget, _directory, _pairs, project_state

_RUN = re.compile(r"[a-f0-9]{32}")
_LIMIT = 4096


def _check(condition):
    if not condition:
        raise ValueError("Invalid transfer")


def _identity(project, scenario):
    _check(isinstance(scenario, str) and smoke._is_custom(scenario))
    common = git(project, "rev-parse", "--git-common-dir").rstrip(b"\n")
    repository = (project / os.fsdecode(common)).resolve(strict=True)
    commit = git(project, "rev-parse", "--verify", "HEAD").strip().decode("ascii")
    tree = clean_commit(project, commit)
    app, steps, _, driver = smoke._scenario(project, scenario)
    spec = acceptance.smoke_spec(project, app, steps, driver, smoke.allow_fallback(steps, driver))
    source = provenance.tree_digest(project, source=True, cancelled=lambda: False)
    _check(source is not None)
    return {
        "version": 1, "repositoryId": sha256(os.fsencode(repository)).hexdigest(),
        "commit": commit, "tree": tree, "sourceDigest": source,
        "scenario": scenario, "specDigest": spec["specDigest"],
    }, spec


def _export(engine, run_id, path):
    _check(_RUN.fullmatch(run_id) and not path.resolve().is_relative_to(engine.project))
    state = project_state(engine.project, engine.root.parent, "core")
    _check(any(row["runId"] == run_id for row in state["open"]))
    with _directory(engine.root / run_id) as directory:
        _, record = _Budget().read(directory, "state.json")
    report = record["report"]
    _check(record["runId"] == report["runId"] == run_id and record["state"] == report["outcome"] == "failed"
           and report["exitCode"] == 1 and report["cleanup"] == "complete"
           and report["failure"]["code"] in ("UI_ASSERTION", "ui_assertion")
           and acceptance.valid_evidence(report))
    facts, spec = _identity(engine.project, report["scenario"])
    step = report["failure"]["step"]
    _check(report["acceptance"] == spec and type(step) is int and 0 < step == len(report["assertions"]) - 1
           and not report["assertions"][-1]["passed"]
           and report["provenance"]["status"] == "measured"
           and report["provenance"]["sourceDigest"] == facts["sourceDigest"])
    data = {**facts, "sourceRun": run_id, "step": step, "assertionId": report["assertions"][-1]["assertionId"]}
    raw = (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(raw)
    return {"sha256": sha256(raw).hexdigest(), "kind": "ui_failure", "exitCode": 0}


def _inspect(project, path, expected):
    _check(acceptance.DIGEST.fullmatch(expected))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        _check(stat.S_ISREG(os.fstat(fd).st_mode))
        raw = file.read(_LIMIT + 1)
    _check(len(raw) <= _LIMIT and sha256(raw).hexdigest() == expected)
    facts = json.loads(raw, object_pairs_hook=_pairs)
    _check(isinstance(facts, dict) and type(facts.get("version")) is int)
    identity, spec = _identity(project, facts["scenario"])
    step, source_run = facts["step"], facts["sourceRun"]
    _check(type(step) is int and 1 <= step < spec["expectedAssertions"]
           and isinstance(source_run, str) and _RUN.fullmatch(source_run))
    expected_data = {**identity, "sourceRun": source_run, "step": step,
                     "assertionId": acceptance.assertion_id(spec["specDigest"], step)}
    _check(facts == expected_data)
    return {"kind": "ui_failure", "facts": expected_data, "historicalOnly": True,
            "nextAction": {"kind": "reproduce_in_this_checkout", "actor": "agent"}, "exitCode": 0}


def handle(engine, args):
    try:
        if args.transfer == "export":
            return _export(engine, args.run_id, Path(args.output))
        return _inspect(engine.project, Path(args.file), args.sha256)
    except (Fault, OSError, KeyError, ValueError, TypeError, RuntimeError, RecursionError):
        return {"error": {"code": "HANDOFF_UNVERIFIED",
                          "message": "Check the trusted digest, clean linked worktree, source, UI failure and file path."},
                "exitCode": 2}

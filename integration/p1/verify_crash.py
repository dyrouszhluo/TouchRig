#!/usr/bin/env python3
"""Reproduce and fix a Swift crash in a disposable copy of ScanLogin on a simulator."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[2]
SCENARIO = "diagnose-scan-500"


def require(value, explanation):
    if not value:
        raise RuntimeError(explanation)


def run(executable, project, parent=None):
    export = project.parent / ("after" if parent else "before")
    command = [executable, "--project", project, "--json", "scenario", "run", SCENARIO,
               "--variant", "fixed", "--fresh", "--request-id", uuid.uuid4().hex, "--export", export]
    if parent:
        command.extend(["--parent-run", parent])
    result = subprocess.run(command, timeout=600, capture_output=True, text=True,
                            env={**os.environ, "APPLOOP_HOME": str(project.parent / "state")})
    report = json.loads(result.stdout)
    require(report.get("cleanup") == "complete", "Incomplete simulator cleanup or missing report.")
    require(result.returncode == report.get("exitCode"), "Exit code differs from report.")
    require(report.get("inputs", {}).get("sample") is False, "Expected a local project build.")
    return report


def verify(executable, export=None):
    if export is not None:
        export.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="apploop-crash-") as scratch:
        project = Path(scratch) / "fixture"
        shutil.copytree(ROOT / "examples/scan-login", project,
                        ignore=shutil.ignore_patterns("build", "DerivedData", ".apploop", "xcuserdata"))
        # @sample would silently select the engine's bundled, unmodified example.
        scene = json.loads((project / "scenarios/scan-login.json").read_text())
        scene["name"] = SCENARIO
        scene["app"]["path"] = "ScanLogin.xcodeproj"
        config = project / ".apploop/scenarios"
        config.mkdir(parents=True)
        (config / (SCENARIO + ".json")).write_text(json.dumps(scene))
        view = project / "ScanLogin/ContentView.swift"
        original = view.read_text()
        marker = "} catch LoginError.httpStatus(let status) {\n"
        require(original.count(marker) == 1, "HTTP error handler changed. Review the fixture.")
        insertion = original.index(marker) + len(marker)
        line = original[:insertion].count("\n") + 1
        view.write_text(original[:insertion] +
                        '                if status == 500 { fatalError("simulator diagnostic probe") }\n' +
                        original[insertion:])
        broken = run(executable, project)
        failure = broken.get("failure") or {}
        require(broken["exitCode"] == 4 and failure.get("code") == "APP_CRASHED",
                "Expected a matching crash. Check local diagnostic report availability.")
        events = json.loads((project.parent / "before/timeline.json").read_text())["events"]
        require(any(row.get("failureCode") == "APP_CRASHED" and row["step"] == failure["step"]
                    for row in events), "Timeline lost the crash category or step.")
        junit = ET.parse(project.parent / "before/junit.xml")
        issue = junit.find(".//error")
        require(issue is not None and issue.get("type") == "APP_CRASHED"
                and f"{view.name}:{line}" in issue.get("message", ""), "Missing crash location in JUnit.")
        crash = failure["crash"]
        require(crash.get("symbolication") == "matched"
                and crash["frames"][:1] == [{"file": view.name, "line": line}],
                "Expected the matching architecture, dSYM UUID and injected source line.")
        view.write_text(original)
        fixed = run(executable, project, broken["runId"])
        require(fixed["parentRun"] == broken["runId"] and fixed["runId"] != broken["runId"]
                and fixed["inputs"]["sourceDigest"] != broken["inputs"]["sourceDigest"],
                "Expected a fresh linked build of the restored source.")
        require(fixed["exitCode"] == 0 and fixed["outcome"] == "passed"
                and len(fixed["assertions"]) == 7 and all(a["passed"] for a in fixed["assertions"]),
                "Restored login flow did not pass all seven assertions.")
        if export is not None:
            for phase in ("before", "after"):
                (export / phase).mkdir(mode=0o700)
                for name in ("report.json", "timeline.json", "junit.xml"):
                    shutil.copyfile(project.parent / phase / name, export / phase / name)
        return {"failure": failure, "timeline": "APP_CRASHED", "junit": issue.get("type"),
                "restored": {"passed": 7, "linked": True}, "cleanup": "complete"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apploop", type=Path, default=ROOT / "bin/apploop")
    parser.add_argument("--export", type=Path, help="New directory for both reports, timelines and JUnit XML.")
    args = parser.parse_args()
    print(json.dumps(verify(args.apploop.resolve(), args.export), indent=2))

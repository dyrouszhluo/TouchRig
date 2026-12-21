"""Detached run worker. The inherited lease stays open through finalization."""

import json
import os
from pathlib import Path
import sys

from .core import Engine, _failure


def _cancelled_report(scenario):
    report = _failure(scenario, "CANCELLED", "Run was cancelled.", cleanup="complete")
    report.update(outcome="cancelled", exitCode=5)
    return report


def _execute(engine, run_id, run):
    params = run["params"]
    scenario = params["scenario"]

    def cancelled():
        return bool(engine._load(run_id)["cancelRequests"])

    def progress(message):
        with engine._locked():
            current = engine._load(run_id)
            current["progress"] = message
            engine._save(current)

    try:
        if cancelled():
            return _cancelled_report(scenario)
        from .runner import execute
        report = execute(engine.project, scenario, params["variant"],
                         engine.root / run_id / "work", cancelled, progress)
        if (type(report) is not dict or report.get("outcome") not in
                ("passed", "failed", "cancelled", "error") or
                report.get("cleanup") not in ("complete", "failed") or
                type(report.get("exitCode")) is not int or not 0 <= report["exitCode"] <= 5):
            raise ValueError("Invalid runner report")
        json.dumps(report, allow_nan=False)
        return report
    except Exception:
        return _failure(scenario, "WORKER_ERROR", "The runner stopped unexpectedly.")


def main():
    project, run_id, lease = sys.argv[1:]
    os.umask(0o077)
    # Keep the descriptor open in this process, with close-on-exec for runner children.
    os.set_inheritable(int(lease), False)
    engine = Engine(Path(project))
    with engine._locked():
        run = engine._load(run_id)
        if not run["cancelRequests"]:
            run["state"] = "running"
            engine._save(run)
    report = _execute(engine, run_id, run)
    with engine._locked():
        current = engine._load(run_id)
        if current["cancelRequests"] and report["outcome"] == "passed":
            report.update(outcome="cancelled", exitCode=5,
                          failure=_cancelled_report(run["params"]["scenario"])["failure"])
        engine._finish(current, report)


if __name__ == "__main__":
    main()

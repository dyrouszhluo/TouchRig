#!/usr/bin/env python3
"""Minimal CLI entrypoint calling Control v1 InMemoryControlEngine directly."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from control_v1 import (
    ControlError,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    InMemoryControlEngine,
    exit_code_for_state,
)


def _load_engine(state_file: Optional[str], project_id: str) -> InMemoryControlEngine:
    if state_file and os.path.exists(state_file):
        with open(state_file, "r", encoding="utf-8") as fh:
            return InMemoryControlEngine.from_state(json.load(fh))
    return InMemoryControlEngine(project_id=project_id)


def _save_engine(state_file: Optional[str], engine: InMemoryControlEngine) -> None:
    if not state_file:
        return
    parent = os.path.dirname(os.path.abspath(state_file))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as fh:
        json.dump(engine.export_state(), fh, sort_keys=True)


def run_cli(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="apploop-control", description="Control v1 CLI")
    parser.add_argument("--project", default="demo-project", help="Project ID")
    parser.add_argument("--state-file", default=None, help="Optional JSON file for multi-call state")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("describe")

    p_submit = sub.add_parser("submit")
    p_submit.add_argument("--request-id", required=True)
    p_submit.add_argument("--scenario", required=True)
    p_submit.add_argument("--params", default="{}")
    p_submit.add_argument("--wait", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--run-id", required=True)
    p_status.add_argument("--cursor", type=int, default=0)

    p_cancel = sub.add_parser("cancel")
    p_cancel.add_argument("--run-id", required=True)
    p_cancel.add_argument("--reason", default=None)

    p_report = sub.add_parser("report")
    p_report.add_argument("--run-id", required=True)

    p_artifact = sub.add_parser("artifact")
    p_artifact.add_argument("--run-id", required=True)
    p_artifact.add_argument("--artifact-id", required=True)
    p_artifact.add_argument("--offset", type=int, default=0)
    p_artifact.add_argument("--limit", type=int, default=1024)

    args = parser.parse_args(argv)
    engine = _load_engine(args.state_file, args.project)

    try:
        exit_code = EXIT_OK
        result: Dict[str, Any]
        if args.command == "describe":
            result = engine.describe()
        elif args.command == "submit":
            try:
                params = json.loads(args.params)
            except json.JSONDecodeError as exc:
                raise ControlError(
                    "INVALID_PARAMS",
                    f"Invalid JSON for --params: {exc}",
                    exit_code=EXIT_CONFIG_ERROR,
                ) from exc
            result = engine.submit(
                request_id=args.request_id,
                scenario=args.scenario,
                params=params,
                wait=args.wait,
            )
            exit_code = exit_code_for_state(result["state"], wait=args.wait)
        elif args.command == "status":
            result = engine.status(run_id=args.run_id, cursor=args.cursor)
        elif args.command == "cancel":
            result = engine.cancel(run_id=args.run_id, reason=args.reason)
        elif args.command == "report":
            result = engine.report(run_id=args.run_id)
        elif args.command == "artifact":
            result = engine.artifact(
                run_id=args.run_id,
                artifact_id=args.artifact_id,
                offset=args.offset,
                limit=args.limit,
            )
        else:
            raise ControlError("UNKNOWN_COMMAND", f"Unknown command: {args.command}")

        _save_engine(args.state_file, engine)
        sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
        return exit_code
    except ControlError as err:
        sys.stdout.write(json.dumps(err.to_dict(), sort_keys=True) + "\n")
        return err.exit_code


if __name__ == "__main__":
    raise SystemExit(run_cli())

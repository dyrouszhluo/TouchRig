#!/usr/bin/env python3
"""Unit and integration tests for Control v1 (P08)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Tuple

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.join(ROOT, "clients") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "clients"))

from control_v1 import CATALOG, ControlError, FakeClock, InMemoryControlEngine
from mcp_client import MinimalMcpClient


def run_cli_cmd(args: List[str], state_file: str) -> Tuple[int, Dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "cli.py"), "--state-file", state_file, *args],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout.strip())
    return proc.returncode, payload


class ControlV1EngineTests(unittest.TestCase):
    def test_idempotent_submit_and_param_conflict(self) -> None:
        clock = FakeClock(start_ms=1000)
        eng = InMemoryControlEngine(clock=clock)

        first = eng.submit(
            request_id="req-1",
            scenario="scan-login-pass",
            params={"a": 1, "b": 2},
            wait=True,
        )
        self.assertEqual(first["runId"], "r1")
        self.assertFalse(first["deduplicated"])
        self.assertEqual(eng.execution_count, 1)

        # Same requestId + semantically identical params (different key order) -> no re-run
        dup = eng.submit(
            request_id="req-1",
            scenario="scan-login-pass",
            params={"b": 2, "a": 1},
            wait=True,
        )
        self.assertEqual(dup["runId"], "r1")
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(eng.execution_count, 1)

        # Same requestId + different params -> REQUEST_ID_CONFLICT
        with self.assertRaises(ControlError) as ctx:
            eng.submit(
                request_id="req-1",
                scenario="scan-login-pass",
                params={"a": 999},
                wait=True,
            )
        self.assertEqual(ctx.exception.code, "REQUEST_ID_CONFLICT")
        self.assertEqual(eng.execution_count, 1)

    def test_cancel_and_post_cancel_recovery_queries(self) -> None:
        clock = FakeClock(start_ms=5000)
        eng = InMemoryControlEngine(clock=clock)

        sub = eng.submit(request_id="req-slow", scenario="scan-login-slow", wait=False)
        run_id = sub["runId"]
        self.assertEqual(sub["state"], "running")

        st1 = eng.status(run_id=run_id, cursor=0)
        self.assertEqual(st1["state"], "running")
        self.assertEqual(len(st1["events"]), 2)
        cursor = st1["nextCursor"]

        cancelled = eng.cancel(run_id=run_id, reason="timeout_guard")
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["cleanup"], "complete")

        # Incremental status query after cancel recovers cancellation event
        st2 = eng.status(run_id=run_id, cursor=cursor)
        self.assertEqual(st2["state"], "cancelled")
        self.assertEqual(st2["cleanup"], "complete")
        self.assertEqual(len(st2["events"]), 1)
        self.assertEqual(st2["events"][0]["type"], "run.cancelled")

        # Report and artifact remain queryable after cancel
        rep = eng.report(run_id=run_id)
        self.assertEqual(rep["outcome"], "cancelled")
        self.assertEqual(rep["cleanup"], "complete")
        self.assertIn("frame-stats", rep["evidence"])

        art = eng.artifact(run_id=run_id, artifact_id="frame-stats", offset=0, limit=32)
        self.assertEqual(art["offset"], 0)
        self.assertFalse(art["eof"])
        art2 = eng.artifact(run_id=run_id, artifact_id="frame-stats", offset=32, limit=256)
        self.assertTrue(art2["eof"])
        full = art["data"] + art2["data"]
        self.assertIn("[REDACTED]", full)


class CliMcpEquivalenceTests(unittest.TestCase):
    def test_cli_and_mcp_equivalence_full_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "state.json")
            client = MinimalMcpClient(os.path.join(ROOT, "mcp_server.py"))
            try:
                init = client.request("initialize", {"clientInfo": {"name": "test", "version": "1.0"}})
                self.assertEqual(init["result"]["serverInfo"]["name"], "apploop-control-v1")

                tools = client.request("tools/list")["result"]["tools"]
                self.assertEqual([t["name"] for t in tools], [op["mcpName"] for op in CATALOG])

                # 1. describe
                rc_desc, cli_desc = run_cli_cmd(["describe"], state_file)
                mcp_desc = client.call_tool("apploop_describe", {})
                self.assertEqual(rc_desc, 0)
                self.assertFalse(mcp_desc["isError"])
                self.assertEqual(cli_desc, mcp_desc["structuredContent"])

                # 2. submit pass
                rc_p, cli_p = run_cli_cmd(
                    ["submit", "--request-id", "req-p", "--scenario", "scan-login-pass", "--wait"],
                    state_file,
                )
                mcp_p = client.call_tool(
                    "apploop_submit",
                    {"requestId": "req-p", "scenario": "scan-login-pass", "wait": True},
                )
                self.assertEqual(rc_p, 0)
                self.assertEqual(cli_p, mcp_p["structuredContent"])

                # 3. submit fail (CLI exit code 1, same structured payload)
                rc_f, cli_f = run_cli_cmd(
                    ["submit", "--request-id", "req-f", "--scenario", "scan-login-fail", "--wait"],
                    state_file,
                )
                mcp_f = client.call_tool(
                    "apploop_submit",
                    {"requestId": "req-f", "scenario": "scan-login-fail", "wait": True},
                )
                self.assertEqual(rc_f, 1)
                self.assertEqual(cli_f, mcp_f["structuredContent"])

                # 4. duplicate requestId -> idempotent
                rc_dup, cli_dup = run_cli_cmd(
                    ["submit", "--request-id", "req-p", "--scenario", "scan-login-pass", "--wait"],
                    state_file,
                )
                mcp_dup = client.call_tool(
                    "apploop_submit",
                    {"requestId": "req-p", "scenario": "scan-login-pass", "wait": True},
                )
                self.assertEqual(rc_dup, 0)
                self.assertEqual(cli_dup, mcp_dup["structuredContent"])
                self.assertTrue(cli_dup["deduplicated"])

                # 5. conflicting requestId -> structured error
                rc_conf, cli_conf = run_cli_cmd(
                    ["submit", "--request-id", "req-p", "--scenario", "scan-login-fail"],
                    state_file,
                )
                mcp_conf = client.call_tool(
                    "apploop_submit",
                    {"requestId": "req-p", "scenario": "scan-login-fail"},
                )
                self.assertEqual(rc_conf, 2)
                self.assertTrue(mcp_conf["isError"])
                self.assertEqual(cli_conf, mcp_conf["structuredContent"])
                self.assertEqual(cli_conf["error"]["code"], "REQUEST_ID_CONFLICT")

                # 6. async submit + cancel + post-cancel status/report/artifact
                rc_s, cli_s = run_cli_cmd(
                    ["submit", "--request-id", "req-s", "--scenario", "scan-login-slow"],
                    state_file,
                )
                mcp_s = client.call_tool(
                    "apploop_submit",
                    {"requestId": "req-s", "scenario": "scan-login-slow"},
                )
                self.assertEqual(rc_s, 0)
                self.assertEqual(cli_s, mcp_s["structuredContent"])
                run_id = cli_s["runId"]

                rc_c, cli_c = run_cli_cmd(["cancel", "--run-id", run_id, "--reason", "abort"], state_file)
                mcp_c = client.call_tool("apploop_run_cancel", {"runId": run_id, "reason": "abort"})
                self.assertEqual(rc_c, 0)
                self.assertEqual(cli_c, mcp_c["structuredContent"])

                rc_st, cli_st = run_cli_cmd(["status", "--run-id", run_id, "--cursor", "0"], state_file)
                mcp_st = client.call_tool("apploop_run_status", {"runId": run_id, "cursor": 0})
                self.assertEqual(rc_st, 0)
                self.assertEqual(cli_st, mcp_st["structuredContent"])

                rc_rep, cli_rep = run_cli_cmd(["report", "--run-id", run_id], state_file)
                mcp_rep = client.call_tool("apploop_run_report", {"runId": run_id})
                self.assertEqual(rc_rep, 0)
                self.assertEqual(cli_rep, mcp_rep["structuredContent"])

                rc_art, cli_art = run_cli_cmd(
                    ["artifact", "--run-id", run_id, "--artifact-id", "http-login", "--offset", "0", "--limit", "128"],
                    state_file,
                )
                mcp_art = client.call_tool(
                    "apploop_artifact_read",
                    {"runId": run_id, "artifactId": "http-login", "offset": 0, "limit": 128},
                )
                self.assertEqual(rc_art, 0)
                self.assertEqual(cli_art, mcp_art["structuredContent"])
            finally:
                stderr = client.close()
                self.assertIn("mcp server ready", stderr)

    def test_minimal_shell_client_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            project = shutil.copytree(ROOT, os.path.join(tmpdir, "控制 示例"))
            state_file = os.path.join(tmpdir, "shell state.json")
            command = ["sh", os.path.join(project, "clients", "shell_client.sh"), state_file]
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn('"deduplicated": true', proc.stdout)
            self.assertIn('"REQUEST_ID_CONFLICT"', proc.stdout)
            self.assertIn('"outcome": "cancelled"', proc.stdout)
            self.assertIn("[REDACTED]", proc.stdout)
            self.assertFalse(os.path.exists(state_file))
            with open(state_file, "w", encoding="utf-8") as state:
                state.write("keep")
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 2)
            with open(state_file, encoding="utf-8") as state:
                self.assertEqual(state.read(), "keep")


if __name__ == "__main__":
    unittest.main(verbosity=2)

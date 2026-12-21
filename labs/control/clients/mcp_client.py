#!/usr/bin/env python3
"""Minimal MCP stdio test client for Control v1."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional


class MinimalMcpClient:
    def __init__(self, server_script: str, project_id: str = "demo-project") -> None:
        self._proc = subprocess.Popen(
            [sys.executable, server_script, "--project", project_id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._id = 0

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._id += 1
        msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            stderr = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={stderr!r}")
        return json.loads(line)

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        return resp["result"]

    def close(self) -> str:
        if self._proc.stdin:
            self._proc.stdin.close()
        stderr = self._proc.stderr.read() if self._proc.stderr else ""
        if self._proc.stdout:
            self._proc.stdout.close()
        if self._proc.stderr:
            self._proc.stderr.close()
        self._proc.wait(timeout=5)
        return stderr


def run_demo() -> List[Dict[str, Any]]:
    server_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcp_server.py")
    client = MinimalMcpClient(server_path)
    try:
        init = client.request("initialize", {"clientInfo": {"name": "minimal-mcp-client", "version": "1.0"}})
        tools = client.request("tools/list")
        desc = client.call_tool("apploop_describe", {})
        sub1 = client.call_tool(
            "apploop_submit",
            {"requestId": "req-slow-1", "scenario": "scan-login-slow", "params": {"seed": 1}},
        )
        sub_dup = client.call_tool(
            "apploop_submit",
            {"requestId": "req-slow-1", "scenario": "scan-login-slow", "params": {"seed": 1}},
        )
        sub_conflict = client.call_tool(
            "apploop_submit",
            {"requestId": "req-slow-1", "scenario": "scan-login-slow", "params": {"seed": 2}},
        )
        cancel = client.call_tool("apploop_run_cancel", {"runId": "r1", "reason": "mcp_abort"})
        status = client.call_tool("apploop_run_status", {"runId": "r1", "cursor": 0})
        report = client.call_tool("apploop_run_report", {"runId": "r1"})
        artifact = client.call_tool(
            "apploop_artifact_read",
            {"runId": "r1", "artifactId": "frame-stats", "offset": 0, "limit": 64},
        )
        return [init, tools, desc, sub1, sub_dup, sub_conflict, cancel, status, report, artifact]
    finally:
        client.close()


if __name__ == "__main__":
    results = run_demo()
    print(json.dumps(results, indent=2, sort_keys=True))

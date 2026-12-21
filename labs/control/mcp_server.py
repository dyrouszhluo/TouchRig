#!/usr/bin/env python3
"""Minimal MCP stdio server calling Control v1 InMemoryControlEngine directly."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, Optional

from control_v1 import CATALOG, ControlError, InMemoryControlEngine, PROTOCOL_VERSION

MCP_PROTOCOL_VERSION = "2024-11-05"


class McpControlServer:
    """JSON-RPC 2.0 MCP server backed directly by InMemoryControlEngine."""

    def __init__(self, engine: InMemoryControlEngine) -> None:
        self.engine = engine

    def handle_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}

        # Notifications have no id and expect no response.
        if req_id is None and method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "serverInfo": {
                        "name": "apploop-control-v1",
                        "version": PROTOCOL_VERSION,
                    },
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            tools = [
                {
                    "name": op["mcpName"],
                    "description": op["description"],
                    "inputSchema": op["inputSchema"],
                }
                for op in CATALOG
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            return self._call_tool(req_id, name, arguments)

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _call_tool(
        self, req_id: Any, name: Optional[str], args: Dict[str, Any]
    ) -> Dict[str, Any]:
        try:
            if name == "apploop_describe":
                payload = self.engine.describe()
            elif name == "apploop_submit":
                payload = self.engine.submit(
                    request_id=args.get("requestId", ""),
                    scenario=args.get("scenario", ""),
                    params=args.get("params"),
                    wait=bool(args.get("wait", False)),
                )
            elif name == "apploop_run_status":
                payload = self.engine.status(
                    run_id=args.get("runId", ""),
                    cursor=args.get("cursor", 0),
                )
            elif name == "apploop_run_cancel":
                payload = self.engine.cancel(
                    run_id=args.get("runId", ""),
                    reason=args.get("reason"),
                )
            elif name == "apploop_run_report":
                payload = self.engine.report(run_id=args.get("runId", ""))
            elif name == "apploop_artifact_read":
                payload = self.engine.artifact(
                    run_id=args.get("runId", ""),
                    artifact_id=args.get("artifactId", ""),
                    offset=args.get("offset", 0),
                    limit=args.get("limit", 1024),
                )
            else:
                raise ControlError("UNKNOWN_TOOL", f"Unknown MCP tool: {name}")

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": False,
                    "structuredContent": payload,
                    "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
                },
            }
        except ControlError as err:
            payload = err.to_dict()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "structuredContent": payload,
                    "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
                },
            }

    def serve_stdio(self) -> int:
        sys.stderr.write("apploop-control mcp server ready\n")
        sys.stderr.flush()
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(resp, sort_keys=True) + "\n")
                sys.stdout.flush()
                continue

            resp = self.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, sort_keys=True) + "\n")
                sys.stdout.flush()
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Control v1 MCP stdio server")
    parser.add_argument("--project", default="demo-project", help="Project ID")
    args = parser.parse_args()
    engine = InMemoryControlEngine(project_id=args.project)
    return McpControlServer(engine).serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())

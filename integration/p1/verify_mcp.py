"""Verify AppLoop CLI and MCP interoperability using the official Python SDK."""
import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import uuid



async def verify(exe, project, scenario):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    def cli(*args):
        result = subprocess.run(
            [str(exe), "--project", str(project), "--json", *args],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return json.loads(result.stdout)

    env = {k: os.environ[k] for k in ("HOME", "PATH", "APPLOOP_HOME", "TMPDIR")
           if k in os.environ}
    server = StdioServerParameters(command=str(exe),
                                    args=["mcp", "serve", "--project", str(project)],
                                    env=env)
    async with stdio_client(server) as channels, ClientSession(*channels) as session:
        await session.initialize()
        listing = await session.list_tools()

        async def call(name, error=False, **arguments):
            response = await session.call_tool("apploop_" + name, arguments=arguments)
            assert bool(response.isError) == error, response.content
            obj = json.loads(response.content[0].text)
            assert response.structuredContent == obj
            return obj

        description = await call("describe")
        assert {t.name for t in listing.tools} == {t["name"] for t in description["tools"]}
        assert description["projectId"] == cli("describe")["projectId"]
        assert (await call("doctor"))["ok"]
        assert scenario in {s["name"] for s in (await call("scenario_list"))["scenarios"]}

        key = "mcp-" + uuid.uuid4().hex
        run = (await call("scenario_run", scenario=scenario, requestId=key))["runId"]
        assert cli("scenario", "run", scenario, "--async", "--request-id", key)["runId"] == run
        conflict = await call("scenario_run", error=True, scenario=scenario,
                              requestId=key, variant="buggy")
        assert conflict["error"]["code"] == "REQUEST_CONFLICT"

        while not (await call("run_status", runId=run))["done"]:
            await asyncio.sleep(1)
        report = await call("run_report", runId=run)
        assert cli("run", "report", run) == report
        assert report["outcome"] == "passed" and report["cleanup"] == "complete"
        for artifact in report["artifacts"]:
            offset = 0
            while True:
                chunk = await call("artifact_read", runId=run, artifactId=artifact["id"],
                                   offset=offset, limit=65536)
                data = base64.b64decode(chunk["data"], validate=True)
                assert chunk["offset"] == offset
                offset += len(data)
                assert offset <= artifact["size"]
                if chunk["eof"]:
                    break
                assert data, "Artifact read made no progress"
            assert offset == artifact["size"]
        await call("artifact_read", error=True, runId=run, artifactId="../state.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apploop", required=True, type=Path, help="Absolute executable path")
    parser.add_argument("--project", required=True, type=Path, help="Project root")
    parser.add_argument("--scenario", default="offline-check")
    args = parser.parse_args()
    if not args.apploop.is_absolute():
        parser.error("--apploop must be absolute")
    asyncio.run(asyncio.wait_for(verify(args.apploop, args.project.resolve(), args.scenario),
                                 timeout=480))
    print("PASS: CLI/MCP parity, replay, conflict, artifact transport")


if __name__ == "__main__":
    main()

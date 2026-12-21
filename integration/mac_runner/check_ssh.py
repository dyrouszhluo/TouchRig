#!/usr/bin/env python3
"""Exercise the real SSH client and receiver on an ephemeral loopback server."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import asyncssh

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop.extension_api import Fault
from apploop.mac_runner import handle, write_json


async def verify(base):
    # Keep all subprocesses and AppLoop configuration inside the disposable home.
    os.environ.clear()
    os.environ.update(HOME=str(base), PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                      APPLOOP_HOME=str(base / "app-home"), GIT_CONFIG_GLOBAL="/dev/null",
                      GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                      TMPDIR=str(base))
    project, mirror = base / "project", base / "approved.git"
    project.mkdir()

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", *args], cwd=project,
                                       stderr=subprocess.DEVNULL, text=True).strip()

    git("init", "--quiet", "--template=")
    (project / "source.txt").write_text("reviewed source\n")
    git("add", "source.txt")
    git("-c", "user.name=AppLoop", "-c", "user.email=test@example.invalid",
        "commit", "--quiet", "-m", "Reviewed")
    commit = git("rev-parse", "HEAD")
    git("clone", "--quiet", "--bare", "--no-local", str(project), str(mirror))

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    wrong_key = asyncssh.generate_private_key("ssh-ed25519")
    keyfile = base / "client_key"
    keyfile.write_bytes(client_key.export_private_key())
    keyfile.chmod(0o600)
    commands = []

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == "runner" and key == client_key.convert_to_public()

    async def receive(process):
        if process.command != "apploop runner-receive" or process.subsystem:
            process.exit(1)
            return
        commands.append(process.command)
        try:
            request = await asyncio.wait_for(process.stdin.read(1025), 10)
            if len(request) > 1024:
                process.exit(1)
                return
            child = await asyncio.create_subprocess_exec(
                str(ROOT / "bin/apploop"), "runner-receive", cwd=str(base),
                env=dict(os.environ), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(child.communicate(request.encode()), 15)
            process.stdout.write(output.decode())
            process.exit(child.returncode)
        except Exception:
            process.exit(1)

    listener = await asyncssh.create_server(
        Server, "127.0.0.1", 0, server_host_keys=[host_key], process_factory=receive)
    try:
        port = listener.get_port()
        root = base / ".apploop-admin/runner"
        write_json(root / "client.json", {"version": 1, "projects": {"lab": {
            "path": str(project), "profiles": {"ci": {"transport": "ssh", "alias": "loopback"}}}}})
        write_json(root / "receiver.json", {"version": 1, "projects": {"lab": {
            "repository": str(mirror), "profiles": {"ci": {"scenarios": ["offline-check"],
            "commits": [commit], "resources": ["runner"], "timeoutSeconds": 60}}}}})
        known = base / "known_hosts"
        known.write_bytes(f"[127.0.0.1]:{port} ".encode() + host_key.export_public_key())
        config = root / "ssh_config"
        config.write_text(f"""Host loopback
    HostName 127.0.0.1
    Port {port}
    User runner
    IdentityFile "{keyfile}"
    IdentityAgent none
    IdentitiesOnly yes
    UserKnownHostsFile "{known}"
    GlobalKnownHostsFile /dev/null
""")
        config.chmod(0o600)

        async def call(action, **args):
            return await asyncio.to_thread(handle, "runner_" + action, args,
                                           project, base / "app-home")

        args = dict(projectId="lab", profile="ci", commit=commit,
                    scenario="offline-check", requestId="ssh-check")
        first = await call("submit", **args)
        assert not first["replayed"]
        job = first["jobId"]
        replay = await call("submit", **args)
        assert replay["replayed"] and replay["jobId"] == job
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            report = await call("report", jobId=job)
            if report.get("evidence") is not None:
                break
            await asyncio.sleep(0.2)
        else:
            await call("cancel", jobId=job)
            raise RuntimeError("Runner timed out")
        assertions = report["evidence"]["assertions"]
        assert report["state"] == "passed" and report["exitCode"] == 0, report
        assert report["cleanup"] == "complete" and len(assertions) == 5
        assert all(item["passed"] for item in assertions)
        assert not (root / "state/jobs" / job / "work").exists()
        count = len(commands)
        known.write_bytes(f"[127.0.0.1]:{port} ".encode() + wrong_key.export_public_key())
        try:
            await call("report", jobId=job)
        except Fault as error:
            assert error.code == "RUNNER_TRANSPORT_UNAVAILABLE", error.code
        else:
            raise AssertionError("Untrusted host key accepted")
        assert len(commands) == count
        print(json.dumps({"transport": "ssh-loopback", "scenario": "offline-check",
                          "replay": True, "assertions": len(assertions),
                          "cleanup": "complete", "unknownHostKeyRejected": True, "ok": True}))
    finally:
        listener.close()
        await listener.wait_closed()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="al-ssh-") as directory:
        asyncio.run(verify(Path(directory).resolve()))

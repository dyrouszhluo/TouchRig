#!/usr/bin/env python3
"""Build the registered iOS sample commit through a real local stdio receiver."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop.mac_runner import write_json


def verify(base):
    launcher = ROOT / "bin/apploop"
    project, mirror = base / "project", base / "approved.git"
    registry = base / ".apploop-admin/runner"
    env = dict(os.environ, HOME=str(base), APPLOOP_HOME=str(base / "app-home"),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    # Only the bundled app is registered. The receiver runs outside this checkout.
    shutil.copytree(ROOT / "examples/scan-login", project, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "xcuserdata", "DerivedData", "build"))

    def git(*args):
        return subprocess.check_output(["/usr/bin/git", *args], cwd=project, env=env,
                                       stderr=subprocess.DEVNULL, text=True, timeout=30).strip()

    git("init", "--quiet")
    git("add", ".")
    git("-c", "user.name=AppLoop", "-c", "user.email=test@example.invalid", "commit",
        "--quiet", "-m", "Registered iOS sample")
    commit = git("rev-parse", "HEAD")
    git("clone", "--quiet", "--bare", "--no-local", str(project), str(mirror))
    registry.parent.mkdir(mode=0o700)
    registry.mkdir(mode=0o700)
    write_json(registry / "client.json", {"version": 1, "projects": {"lab": {
        "path": str(project), "profiles": {"ci": {
            "transport": "local", "trust": "local-only", "launcher": str(launcher)}}}}})
    write_json(registry / "receiver.json", {"version": 1, "projects": {"lab": {
        "repository": str(mirror), "profiles": {"ci": {
            "scenarios": ["ios-smoke"], "commits": [commit], "resources": ["isolated-ios"],
            "timeoutSeconds": 600}}}}})

    def command(*args):
        result = subprocess.run([launcher, "--json", "--project", project, "runner", *args],
                                env=env, cwd=base, capture_output=True, timeout=30)
        data = json.loads(result.stdout)
        if not data.get("ok"):
            raise RuntimeError(data.get("error", {}).get("code", "runner call failed"))
        return data

    args = ("submit", "--project-id", "lab", "--profile", "ci", "--commit", commit,
            "--scenario", "ios-smoke", "--request-id", uuid.uuid4().hex)
    job = command(*args)
    job_id = job["jobId"]
    terminal = False
    try:
        second = command(*args)
        if not second["replayed"] or second["jobId"] != job_id:
            raise RuntimeError("runner submission was duplicated")
        deadline = time.monotonic() + 690
        while time.monotonic() < deadline:
            result = command("report", "--job-id", job_id)
            if result.get("evidence") is not None:
                terminal = True
                break
            time.sleep(2)
        if not terminal:
            raise RuntimeError("runner timeout")
        evidence = result["evidence"]
        assertions = evidence.get("assertions", [])
        if (result["state"] != "passed" or result["exitCode"] or result["cleanup"] != "complete"
                or not assertions or not all(a["passed"] for a in assertions)
                or (registry / "state/jobs" / job_id / "work").exists()):
            raise RuntimeError(f"runner failed: {result['state']} / {evidence.get('failureCode')}")
        print(json.dumps({"transport": "local-stdio", "scenario": "ios-smoke", "replay": True,
                          "assertions": len(assertions), "cleanup": "complete", "ok": True}))
    finally:
        if not terminal:
            command("cancel", "--job-id", job_id)
            for _ in range(90):
                if command("report", "--job-id", job_id).get("evidence") is not None:
                    break
                time.sleep(1)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="al-receiver-") as directory:
        verify(Path(directory).resolve())

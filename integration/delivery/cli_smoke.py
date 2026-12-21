#!/usr/bin/python3
"""Run the integrated delivery CLI with an isolated offline profile and PTY."""

import contextlib
import io
import json
import os
from pathlib import Path
import pty
import runpy
import select
import signal
import sys
import time
import traceback
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from apploop.cli import main


def call(project, operation, expected=0, **options):
    argv = ["--project", str(project), "--json", "delivery", operation]
    for key, value in options.items():
        argv.extend(["--" + key.replace("_", "-"), value])
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = main(argv)
    if status != expected or not stdout.getvalue():
        raise RuntimeError(f"Delivery CLI {operation} returned {status}: {stdout.getvalue()}{stderr.getvalue()}")
    return json.loads(stdout.getvalue())


def approve(project, delivery_id, stage, digest):
    pid, terminal = pty.fork()
    if pid == 0:
        argv = ["--project", str(project), "delivery", "approve",
                "--delivery-id", delivery_id, "--stage", stage, "--digest", digest]
        try:
            code = main(argv)
        except BaseException:
            traceback.print_exc()
            code = 1
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
    output = bytearray()
    deadline = time.monotonic() + 30
    answered = False
    try:
        while time.monotonic() < deadline:
            if not select.select([terminal], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            try:
                chunk = os.read(terminal, 65536)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
            if not answered and b"Type the full review digest" in output:
                os.write(terminal, digest.encode() + b"\n")
                answered = True
        exited, status = os.waitpid(pid, os.WNOHANG)
        if not exited:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out waiting for {stage} approval")
            _, status = os.waitpid(pid, 0)
        pid = None
        if not answered or os.waitstatus_to_exitcode(status) != 0:
            raise RuntimeError(f"{stage} approval did not complete: {output.decode(errors='replace')}")
    finally:
        os.close(terminal)
        if pid is not None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def smoke():
    fixture = runpy.run_path(str(ROOT / "tests/test_delivery.py"))["ReleaseTest"]()
    try:
        fixture.setUp()
        with patch.dict(os.environ, {"APPLOOP_HOME": str(fixture.home)}):
            project = fixture.project
            release = call(project, "plan", profile="fixture", commit=fixture.commit_id)
            options = {"delivery_id": release["deliveryId"]}
            release = call(project, "verify", **options)
            for stage in ("sign", "upload", "beta", "publish"):
                digest = release["stages"][stage]["reviewDigest"]
                approve(project, release["deliveryId"], stage, digest)
                if stage == "upload":
                    (fixture.admin / "ambiguous-upload").touch()
                    failed = call(project, "execute", expected=4, stage=stage, **options)
                    assert failed["error"]["code"] == "DELIVERY_RECONCILE", failed
                    status = call(project, "status", **options)
                    assert status["stages"][stage]["status"] == "reconcile", status
                release = call(project, "execute", stage=stage, **options)
                assert release["stages"][stage]["status"] == "complete", release
            ledger = (fixture.admin / "ledger" / "submissions").read_text()
            assert ledger == "upload\nbeta\npublish\n", ledger
            print("Sandbox delivery CLI completed all four approved stages and reconciled the upload once.")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    smoke()

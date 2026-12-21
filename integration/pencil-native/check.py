#!/usr/bin/env python3
"""Exercise the production Swift transport against the local Pencil Pad."""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop import pad  # noqa: E402


class FakeBackend:
    """A receipt provider with request ID replay, scoped to this run."""

    def __init__(self):
        self.count = 0
        self.saved = {}
        self.actions = []

    def __call__(self, project, operation, args):
        if operation != "pencil":
            raise ValueError("Unexpected operation")
        key = args["requestId"]
        action = args["action"]
        self.actions.append((action, key))
        if key in self.saved:
            return self.saved[key]
        if action == "stroke":
            self.count += 1
        elif action == "undo":
            self.count -= 1
        elif action != "status":
            raise ValueError("Unexpected action")
        points = len(args.get("points", []))
        result = {"ok": True, "exitCode": 0, "receipt": {
            "canvasFound": True, "strokeCount": self.count,
            "injectedStrokeCount": self.count, "pointCount": points, "sdkPosted": points,
        }}
        self.saved[key] = result
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", help="Running disposable InputLab iPad session ID")
    parser.add_argument("--project", type=Path, help="Project owning that session")
    args = parser.parse_args()
    if bool(args.session) != bool(args.project):
        parser.error("--session and --project must be supplied together")

    backend = FakeBackend()
    project = args.project.resolve() if args.project else ROOT
    session = args.session or "a" * 32
    if not pad.SESSION_ID.fullmatch(session):
        parser.error("Invalid session ID")
    if args.session:
        status = pad.sessions.call(project, "status", {"sessionId": session})
        info = status.get("session", {})
        if not (status.get("ok") and info.get("state") == "running"
                and info.get("model") == "ipad" and info.get("name") == "InputLab"
                and info.get("expiresAt", 0) > time.time()):
            print("FAIL: expected a running disposable InputLab iPad session.", file=sys.stderr)
            return 1

    with tempfile.TemporaryDirectory(prefix="pencil-native-") as tmp:
        binary = str(Path(tmp) / "probe")
        source = ROOT / "examples/pencil-companion"
        build = subprocess.run(["xcrun", "swiftc", "-parse-as-library",
                                str(source / "Core/PadProtocol.swift"),
                                str(source / "App/PadTransport.swift"),
                                str(Path(__file__).with_name("Probe.swift")), "-o", binary],
                               capture_output=True)
        if build.returncode:
            # Compiler diagnostics contain source paths but never the pairing link.
            sys.stderr.buffer.write(build.stderr)
            return 1
        with pad._Server(("127.0.0.1", 0), project, session, {}, 90) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                link = f"{server.origin}/#token={server.token}\n"
                if args.session:
                    result = subprocess.run([binary], input=link, text=True, capture_output=True,
                                            timeout=75)
                else:
                    with patch.object(pad.sessions, "call", backend):
                        result = subprocess.run([binary], input=link, text=True, capture_output=True,
                                                timeout=75)
            finally:
                server.shutdown()
                thread.join()
        # Only forward fixed messages; never forward transport diagnostics.
        if result.returncode:
            print("FAIL: probe did not confirm receipts; inspect the disposable canvas before retrying.")
            return 1
        if not args.session:
            actions = backend.actions
            if ([a for a, _ in actions] != ["status", "stroke", "stroke", "status", "undo", "status"]
                    or actions[1][1] != actions[2][1] or backend.count != 0):
                print("FAIL: replay or undo was not confirmed.")
                return 1
        print("PASS: status, synthetic stroke, replay, undo; layer=pencilkit-document nativePencil=false")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.TimeoutExpired, ValueError):
        print("FAIL: local probe could not complete; inspect the disposable canvas before retrying.",
              file=sys.stderr)
        sys.exit(1)

#!/usr/bin/env python3
"""Run the real Pencil Pad in iPad Simulator WebKit against an independent Input Lab.

Two disposable simulators. Loopback only. The sender constructs DOM pointer
events and never requests a system Pencil, a camera, or a microphone.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from apploop.device import Device
from apploop.pairing import Pairings
from apploop.sessions import call

BUNDLE = "dev.apploop.padprobe"


class CheckFailed(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def exercise(project, app, sender, sid, status):
    documents = sender.install(app, BUNDLE)
    pairings = Pairings(project)
    try:
        reply = pairings.request(dict(action="start", sessionId=sid, bind="127.0.0.1", allowLan=False))
        require(reply.get("active"), "No loopback pairing")
        sender.launch(BUNDLE, {"APPLOOP_TEST_PAD": reply["url"]}, [])
        del reply
        deadline = time.monotonic() + 60
        receipt = documents / "pad-check.txt"
        while time.monotonic() < deadline:
            state = receipt.read_text() if receipt.exists() else "pending"
            if state == "delivered":
                break
            require(state in {"pending", "loading", "waiting", "sent"}, "WebKit page did not deliver cleanly")
            time.sleep(0.2)
        else:
            raise CheckFailed("WebKit sender timed out")
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            app_state = status()
            lab = app_state.get("lab", {})
            if lab.get("sdkCount", 0) >= 33:
                break
            time.sleep(0.2)
        else:
            raise CheckFailed("No corresponding SDK notifications")
        require(lab["pointCount"] == lab["sdkCount"] == 33 and lab["strokeCount"] == 1,
                "Expected one pen stroke and no finger stroke")
        require(not lab["nativePencilCount"] and lab["forceMinPermille"] < lab["forceMaxPermille"]
                and lab["altitudeMinMrad"] < lab["altitudeMaxMrad"]
                and lab["azimuthMinMrad"] < lab["azimuthMaxMrad"], "Invalid pen telemetry")
        require(app_state["media"]["camera"] == app_state["media"]["microphone"] == "off",
                "The receiver must have media disabled")
        revoked = pairings.request(dict(action="stop", sessionId=sid))
        require(not revoked.get("active"), "Pairing not revoked")
        return dict(sender="iPad simulator WKWebView", input="synthetic PointerEvent", state=state,
                    nativePencil=False, physicalPencilTested=False, receiver=lab)
    finally:
        pairings.close()


def check(work):
    project = work / "project"
    project.mkdir()
    sender_dir = work / "sender"
    sender_dir.mkdir()
    app = sender_dir / "PadProbe.app"
    subprocess.run(["bash", HERE / "build.sh", app], check=True, timeout=120)

    def command(action, **params):
        result = call(project, action, params)
        require(result.get("ok"), f"Receiver rejected {action}")
        return result["session"]

    sid = command("start", demo=True, model="ipad", requestId=uuid.uuid4().hex, ttl=1200)["id"]

    def status():
        return command("status", sessionId=sid)

    try:
        deadline = time.monotonic() + 420
        while time.monotonic() < deadline:
            item = status()
            require(item["state"] not in {"stopped", "error"}, "Input Lab stopped during launch")
            if item.get("pencil", {}).get("canvasFound") and "lab" in item:
                break
            time.sleep(0.5)
        else:
            raise CheckFailed("Input Lab startup timeout")
        sender = Device(sender_dir, model="ipad")
        with sender:
            result = exercise(project, app, sender, sid, status)
        require(sender.cleanup == "complete", "Sender cleanup failed")
    finally:
        command("stop", sessionId=sid)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            item = status()
            if item["state"] in {"stopped", "error"}:
                break
            time.sleep(0.5)
        require(item["cleanup"] == "complete", "Receiver cleanup failed")
    return dict(outcome="passed", cleanup="complete", **result)


def main():
    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        with TemporaryDirectory(prefix="apploop-ipad-webkit-") as scratch:
            work = Path(scratch)
            with patch.dict(os.environ, APPLOOP_HOME=str(work / "state")):
                result = check(work)
        print(json.dumps(result, indent=2))
        return 0
    except CheckFailed as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
    except Exception as error:
        # The launch environment may include the pairing fragment. Never log it.
        print(json.dumps({"outcome": "error", "reason": type(error).__name__}))
    return 1


if __name__ == "__main__":
    sys.exit(main())

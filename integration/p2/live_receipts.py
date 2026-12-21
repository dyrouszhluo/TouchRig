#!/usr/bin/env python3
"""Verify the P2 memory relay at both application delegates without recording media."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop import live
from apploop.device import Device

BUNDLE = "dev.apploop.audioprobe"
DURATION_SECONDS = 4


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_receipts(documents, status, video, audio):
    receipts = {}
    for kind, requested, key, fields in (
        ("camera", video, "videoDelivered", {"received", "width", "height"}),
        ("audio", audio, "audioDelivered", {"received", "sampleRate", "samples"}),
    ):
        file = documents / f"apploop-{kind}-probe.json"
        if not requested:
            require(not file.exists() and status[key] == 0, f"unexpected {kind} delivery")
            continue
        value = json.loads(file.read_text())
        require(set(value) == fields and all(type(n) is int for n in value.values()),
                "probe must report only format and counters")
        require(value["received"] >= 2 and status[key] >= 2, f"no confirmed {kind} delivery")
        if kind == "camera":
            require((value["width"], value["height"]) == (640, 480), "unexpected pixel format")
        else:
            require(value["sampleRate"] == 16000 and value["samples"] == 320, "unexpected PCM format")
            require(value["received"] == status["audioDelivered"],
                    "audio probe and plugin delegate counts differ")
        receipts[kind] = value
    require(not any(p.suffix in (".pcm", ".bgra", ".wav", ".mov") for p in documents.iterdir()),
            "unexpected media file")
    return receipts


def run(selection):
    physical = selection != "synthetic"
    camera = selection != "microphone"
    microphone = selection != "camera"
    mode = "device" if physical else "synthetic"

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    with tempfile.TemporaryDirectory(prefix="apploop-receipts-") as temp:
        work = Path(temp)
        host = live.prepare(work, lambda: False)
        provider = ROOT / "providers" / "ios-camera"
        library = work / "AppLoopCamera.dylib"
        application = work / "AudioProbe.app"
        for script, product in [(provider / "build.sh", library),
                                (provider / "tests/build-audio-probe.sh", application)]:
            subprocess.run(["bash", script, product], check=True, timeout=120)
        device = Device(work)
        with device:
            documents = device.install(application, BUNDLE)
            with live.Relay(host, documents) as relay:
                env = {**relay.env, "APPLOOP_TARGET_BUNDLE": BUNDLE, "APPLOOP_PRIVATE_MEDIA": "1"}
                device.launch(BUNDLE, env, [library])
                deadline = time.monotonic() + 35
                while True:
                    ready = relay.status()
                    if ready.get("videoReady") and ready.get("audioReady"):
                        break
                    require(time.monotonic() < deadline, "application delegates did not subscribe")
                    time.sleep(0.1)
                print(f"Both application delegates ready. Testing {selection} for {DURATION_SECONDS} seconds.",
                      file=sys.stderr, flush=True)
                relay.start({"camera": mode if camera else "off",
                             "microphone": mode if microphone else "off",
                             "allowDevice": physical, "duration": DURATION_SECONDS, "fps": 8})
                deadline = time.monotonic() + (88 if physical else 25)
                while True:
                    status = relay.status()
                    if not status["active"]:
                        break
                    require(time.monotonic() < deadline, "bounded live-host timeout")
                    time.sleep(0.1)
                summary = {key: status[key] for key in (
                    "camera", "microphone", "videoFrames", "audioPackets",
                    "videoDelivered", "audioDelivered", "videoDropped", "audioDropped",
                    "audioReceived", "audioHostDropped", "audioQueueDropped",
                    "audioDisconnectDropped", "audioDeliveryDropped",
                )}
                result = {"relay": summary, "durationSeconds": DURATION_SECONDS}
                try:
                    if status.get("error"):
                        raise RuntimeError(status["error"]["code"])
                    result["appDelegateReceipts"] = check_receipts(documents, status, camera, microphone)
                    if microphone:
                        require(status["audioHostDropped"] == status["audioDropped"] == 0,
                                "audio packet loss")
                        require(status["audioPackets"] == status["audioReceived"] == status["audioDelivered"],
                                "audio packet counts differ across the relay")
                        if not physical:
                            require(status["audioPackets"] == DURATION_SECONDS * 50,
                                    "synthetic audio packet count differs from scheduled count")
                except (RuntimeError, ValueError, FileNotFoundError) as error:
                    result.update(outcome="error", reason=str(error))
                else:
                    result["outcome"] = "passed"
            device.terminate(BUNDLE)
        require(device.cleanup == "complete", "simulator cleanup failed")
        return {**result, "cleanup": device.cleanup}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=["camera", "microphone", "both"])
    parser.add_argument("--allow-device", action="store_true")
    args = parser.parse_args()
    if bool(args.device) != args.allow_device:
        parser.error("--device and --allow-device must be supplied together")
    try:
        report = run(args.device or "synthetic")
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["outcome"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())

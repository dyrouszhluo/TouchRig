#!/usr/bin/env python3
"""Check the synthetic AppLoop video preview and delegates on a disposable iOS Simulator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
from apploop import live
from apploop.device import Device

BUNDLE = "dev.apploop.captureprobe"
REPORT = "capture-probe.json"
COMMAND = "capture-command.txt"
COUNTERS = ("videoCallbacks", "audioCallbacks", "invalidSamples", "previewColoredPixels",
            "previewChanges", "dataOutputs")
VIDEO_FORMAT = {"width": 640, "height": 480, "pixelFormat": "BGRA"}
AUDIO_FORMAT = {"sampleRate": 16000, "channels": 1, "bitsPerChannel": 16, "format": "PCM"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def send_command(documents, command):
    pending = documents / (COMMAND + ".tmp")
    pending.write_text(command)
    pending.replace(documents / COMMAND)


def read_report(documents):
    try:
        report = json.loads((documents / REPORT).read_text())
    except FileNotFoundError:
        return None
    if report.get("error"):
        raise RuntimeError(report["error"])
    require(report.keys() == {*COUNTERS, "phase", "running", "videoFormat", "audioFormat"},
            "unexpected probe receipt fields")
    require(all(type(report[key]) is int and report[key] >= 0 for key in COUNTERS)
            and type(report["running"]) is bool, "invalid probe receipt counters or running state")
    require(report["invalidSamples"] == 0, "a sample did not match its output, connection, or format")
    return report


def wait_for(documents, relay, cancelled, message, predicate, *, seconds=10, streaming=False):
    deadline = time.monotonic() + seconds
    while True:
        if cancelled():
            raise InterruptedError("capture probe interrupted")
        report = read_report(documents)
        status = relay.status()
        if status.get("error"):
            raise RuntimeError(status["error"]["code"])
        if streaming:
            require(status["active"], "synthetic stream ended before the probe completed")
        if report is not None and predicate(report, status):
            return report, status
        require(time.monotonic() < deadline, f"{message}. Last probe receipt: {report}")
        time.sleep(0.1)


def has_moving_preview(report):
    # The 48x36 probe samples the whole preview layer, including the moving bars.
    return report["previewColoredPixels"] >= 48 * 36 // 4 and report["previewChanges"] >= 2


def exercise(documents, relay, cancelled):
    baseline, _ = wait_for(
        documents, relay, cancelled, "combined session or delegate subscriptions did not start",
        lambda report, status: report["phase"] == "combined" and report["running"]
        and status["videoReady"] and status["audioReady"], seconds=35,
    )
    require(baseline["dataOutputs"] == 2
            and all(baseline[key] == 0 for key in (
                "videoCallbacks", "audioCallbacks", "previewColoredPixels", "previewChanges",
            )), "expected both outputs and a blank preview before streaming")

    relay.start({"camera": "synthetic", "microphone": "synthetic", "duration": 30, "fps": 8, "seed": 0})
    combined, combined_status = wait_for(
        documents, relay, cancelled, "combined session did not deliver both sample formats and moving preview pixels",
        lambda report, status: report["phase"] == "combined" and report["running"]
        and report["dataOutputs"] == 2
        and report["videoCallbacks"] >= 2 and report["audioCallbacks"] >= 2
        and report["videoFormat"] == VIDEO_FORMAT and report["audioFormat"] == AUDIO_FORMAT
        and status["videoDelivered"] >= 2 and status["audioDelivered"] >= 2
        and status.get("videoLayer") == "AVCaptureVideoDataOutputDelegate"
        and status.get("audioLayer") == "AVCaptureAudioDataOutputDelegate"
        and has_moving_preview(report), streaming=True,
    )

    send_command(documents, "stop")
    stopped, stopped_status = wait_for(
        documents, relay, cancelled, "session did not stop and release both subscriptions",
        lambda report, status: report["phase"] == "stopped" and not report["running"]
        and not status["videoReady"] and not status["audioReady"], streaming=True,
    )
    quiet, quiet_status = wait_for(
        documents, relay, cancelled, "synthetic capture did not continue while the session was stopped",
        lambda report, status: report["phase"] == "stopped" and not report["running"]
        and status["videoFrames"] >= stopped_status["videoFrames"] + 6
        and status["audioPackets"] >= stopped_status["audioPackets"] + 6,
        seconds=4, streaming=True,
    )
    require(all(quiet[key] == stopped[key] for key in ("videoCallbacks", "audioCallbacks", "previewChanges")),
            "delegate or preview delivery continued after stopping the session")

    send_command(documents, "restart")
    preview_only, final_status = wait_for(
        documents, relay, cancelled, "no moving preview with audio after restarting without the video data output",
        lambda report, status: report["phase"] == "previewOnly" and report["running"]
        and report["dataOutputs"] == 1 and has_moving_preview(report)
        and report["audioFormat"] == AUDIO_FORMAT and report["audioCallbacks"] >= quiet["audioCallbacks"] + 2
        and status["videoFrames"] > quiet_status["videoFrames"]
        and status.get("videoLayer") == "AVCaptureVideoPreviewLayer"
        and status.get("audioLayer") == "AVCaptureAudioDataOutputDelegate",
        streaming=True,
    )
    require(preview_only["videoCallbacks"] == quiet["videoCallbacks"],
            "video callbacks continued after removing the video data output")

    def stream_counts(status):
        return {key: status.get(key) for key in (
            "videoFrames", "audioPackets", "videoDelivered", "audioDelivered", "videoLayer", "audioLayer"
        )}

    return {
        "sources": {"camera": final_status["camera"], "microphone": final_status["microphone"]},
        "combined": {"app": combined, "relay": stream_counts(combined_status)},
        "stopped": {"app": quiet, "relay": stream_counts(quiet_status)},
        "previewWithoutVideoOutput": {"app": preview_only, "relay": stream_counts(final_status)},
    }


def run(cancelled):
    with tempfile.TemporaryDirectory(prefix="apploop-capture-probe-") as temp:
        work = Path(temp)
        host = live.prepare(work, cancelled)
        library = work / "AppLoopCamera.dylib"
        application = work / "CaptureProbe.app"
        for script, product in [(ROOT / "providers/ios-camera/build.sh", library),
                                (HERE / "build.sh", application)]:
            subprocess.run(["bash", script, product], check=True, timeout=120)

        device = Device(work, cancelled)
        try:
            with device:
                documents = device.install(application, BUNDLE)
                with live.Relay(host, documents) as relay:
                    env = {**relay.env, "APPLOOP_TARGET_BUNDLE": BUNDLE, "APPLOOP_PRIVATE_MEDIA": "1"}
                    device.launch(BUNDLE, env, [library])
                    evidence = exercise(documents, relay, cancelled)
                device.terminate(BUNDLE)
                require({path.name for path in documents.iterdir()}
                        == {REPORT, COMMAND, "apploop-camera.json", "apploop-audio.json"},
                        "the probe Documents directory contained unexpected files")
        finally:
            require(device.cleanup == "complete", "simulator cleanup failed")
        return {"outcome": "passed", "cleanup": device.cleanup, **evidence}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    interrupted = False

    def interrupt(*_):
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        report = run(lambda: interrupted)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Verify an app-created WAV from AppLoop synthetic audio on a disposable Simulator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
from apploop import live
from apploop.device import Device

BUNDLE = "dev.apploop.capturerecorderprobe"
SAMPLE_RATE = 16_000
FIRST_TONE, SECOND_TONE = 440, 660
LAYER = "AVCaptureAudioDataOutputDelegate"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(documents, value):
    pending = documents / "recorder-command.tmp"
    pending.write_text(value)
    pending.replace(documents / "recorder-command.txt")


def wait_for(documents, relay, cancelled, label, predicate, *, seconds=10):
    deadline = time.monotonic() + seconds
    while not cancelled():
        try:
            app = json.loads((documents / "recorder-probe.json").read_text())
        except FileNotFoundError:
            app = {}
        status = relay.status()
        if app.get("error"):
            raise RuntimeError(app["error"])
        if status.get("error"):
            raise RuntimeError(status["error"]["code"])
        if app and predicate(app, status):
            return app, status
        require(time.monotonic() < deadline, f"{label}. Last app receipt: {app}")
        time.sleep(0.1)
    raise InterruptedError("recorder check interrupted")


def measure_frequency(samples, sample_rate):
    crossings = [
        index - before / (after - before)
        for index, (before, after) in enumerate(zip(samples, samples[1:]))
        if before <= 0 < after
    ]
    require(len(crossings) >= 2 and max(samples) > 4000 and min(samples) < -4000,
            "recorded PCM lacks a full-amplitude tone")
    return (len(crossings) - 1) * sample_rate / (crossings[-1] - crossings[0])


def verify_recording(path, app):
    with wave.open(str(path), "rb") as recording:
        rate = recording.getframerate()
        count = recording.getnframes()
        require((rate, recording.getnchannels(), recording.getsampwidth(), recording.getcomptype())
                == (SAMPLE_RATE, 1, 2, "NONE"), "expected 16 kHz mono PCM16 WAV")
        data = recording.readframes(count)
    require(len(data) == 2 * count, "WAV data length does not match its header")
    require(count == app["recordedFrames"] == app["tapFrames"], "WAV, recorder and PCM tap disagree")
    boundary = app["firstSegmentFrames"]
    durations = (boundary / rate, (count - boundary) / rate)
    require(all(1 <= duration <= 2 for duration in durations), f"unexpected segment durations {durations}")
    samples = struct.unpack(f"<{count}h", data)
    frequencies = [measure_frequency(segment, rate) for segment in (samples[:boundary], samples[boundary:])]
    for measured, expected in zip(frequencies, (FIRST_TONE, SECOND_TONE)):
        require(abs(measured - expected) < 4, f"measured {measured:.2f} Hz; expected {expected} Hz")
    return {
        "format": "WAV PCM16 mono",
        "sampleRate": rate,
        "frames": count,
        "durationSeconds": count / rate,
        "segmentDurationSeconds": durations,
        "segmentFrequencyHz": [round(frequency, 2) for frequency in frequencies],
        "excludedSeconds": app["interruptedFrames"] / rate,
        "interruption": "app-controlled",
        "tapFrames": app["tapFrames"],
    }


def exercise(documents, relay, cancelled):
    def wait(label, predicate, *, seconds=10):
        return wait_for(documents, relay, cancelled, label, predicate, seconds=seconds)

    def stream(tone):
        relay.start({"microphone": "synthetic", "camera": "off", "tone": tone, "duration": 30})

    baseline, _ = wait("recording did not start",
                       lambda app, status: app["state"] == "recording" and app["running"]
                       and status.get("audioLayer") == LAYER, seconds=35)
    require(baseline["recordedFrames"] == baseline["callbacks"] == 0,
            "received audio before the synthetic source started")

    stream(FIRST_TONE)
    wait("no recorded audio before interruption",
         lambda app, status: app["recordedFrames"] >= SAMPLE_RATE
         and status["audioDelivered"] > 0)
    command(documents, "interrupt")
    paused, _ = wait("interruption did not continue to receive delegate samples",
                     lambda app, status: app["state"] == "interrupted" and app["running"]
                     and app["interruptedFrames"] >= SAMPLE_RATE // 4 and status["active"])
    require(paused["firstSegmentFrames"] == paused["recordedFrames"] == paused["tapFrames"],
            "the recorder or tap advanced during the interruption")

    # Switch sources while the recorder remains paused. The relay reconnects
    # with a fresh receipt before those packets can count toward the check.
    stream(SECOND_TONE)
    switched, _ = wait("second tone did not reach the interrupted app",
                       lambda app, status: app["state"] == "interrupted"
                       and status["tone"] == SECOND_TONE and status["audioDelivered"] >= 12
                       and app["interruptedFrames"] > paused["interruptedFrames"])
    require(switched["recordedFrames"] == switched["tapFrames"] == paused["recordedFrames"],
            "the file or tap advanced while switching sources during the interruption")

    command(documents, "resume")
    wait("recording did not resume",
         lambda app, status: app["state"] == "recording"
         and app["recordedFrames"] >= paused["recordedFrames"] + SAMPLE_RATE and status["active"])
    command(documents, "stop")
    stopped, _ = wait("recording did not finalize",
                      lambda app, status: app["state"] == "stopped" and not app["running"]
                      and not status["audioReady"])
    return verify_recording(documents / "recording.wav", stopped)


def run(cancelled):
    with tempfile.TemporaryDirectory(prefix="apploop-capture-recorder-") as temp:
        work = Path(temp)
        host = live.prepare(work, cancelled)
        library = work / "AppLoopCamera.dylib"
        application = work / "CaptureRecorderProbe.app"
        for script, product in [(ROOT / "providers/ios-camera/build.sh", library),
                                (HERE / "build.sh", application)]:
            subprocess.run(["bash", script, product], check=True, timeout=120)

        device = Device(work, cancelled)
        try:
            with device:
                documents = device.install(application, BUNDLE)
                with live.Relay(host, documents) as relay:
                    env = {**relay.env, "APPLOOP_CAMERA": "0", "APPLOOP_TARGET_BUNDLE": BUNDLE,
                           "APPLOOP_CAPTURE_RECORDING": "1"}
                    device.launch(BUNDLE, env, [library])
                    evidence = exercise(documents, relay, cancelled)
                device.terminate(BUNDLE)
        finally:
            require(device.cleanup == "complete", "simulator cleanup failed")
        return {"outcome": "passed", "source": "synthetic", "deliveryLayer": LAYER,
                "recordingLayer": "CaptureKit AVAudioFile", "cleanup": device.cleanup, **evidence}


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
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, EOFError, wave.Error) as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

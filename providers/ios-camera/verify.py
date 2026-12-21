#!/usr/bin/env python3
"""Verify video and audio delegate delivery on an owned iOS Simulator."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

PROVIDER = Path(__file__).resolve().parent
ROOT = PROVIDER.parent.parent
BUNDLE = "dev.apploop.audioprobe"
MODALITIES = ("camera", "audio")
PIXEL = [5, 19, 70, 255]


def run(command, stage, timeout, cancelled, *, private=False):
    if cancelled():
        raise InterruptedError("interrupted")
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, text=True, errors="replace",
    ) as proc:
        deadline = time.monotonic() + timeout
        completed = False
        try:
            while not cancelled() and time.monotonic() < deadline:
                try:
                    output, _ = proc.communicate(timeout=0.2)
                    completed = True
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                if cancelled():
                    raise InterruptedError("interrupted")
                raise RuntimeError(f"{stage} timed out after {timeout} seconds")
        finally:
            if not completed:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if proc.returncode:
            detail = output.strip() if not private else "check local camera and microphone availability and consent"
            raise RuntimeError(f"{stage} failed ({proc.returncode}): {detail}")


def read_record(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def wait_for(documents, description, predicate, cancelled):
    deadline = time.monotonic() + 15
    while not cancelled() and time.monotonic() < deadline:
        status = {kind: read_record(documents / f"apploop-{kind}.json") for kind in MODALITIES}
        probe = {kind: read_record(documents / f"apploop-{kind}-probe.json") for kind in MODALITIES}
        if predicate(status, probe):
            return status, probe
        time.sleep(0.1)
    if cancelled():
        raise InterruptedError("interrupted")
    states = ", ".join(f"{kind}={status[kind].get('state', 'no receipt')}" for kind in MODALITIES)
    raise RuntimeError(f"timed out waiting for {description} ({states})")


def write_marker(documents, kind, contents=b""):
    marker = documents / f"apploop-{kind}.play"
    staging = marker.with_suffix(".tmp")
    staging.write_bytes(contents)
    staging.replace(marker)


def verify(documents, media, device_mode, cancelled):
    wait_for(documents, "both delegate subscriptions",
             lambda status, _: all(status[kind].get("ready") for kind in MODALITIES), cancelled)

    replay_count = 0
    if not device_mode:
        (documents / "apploop-camera.bgra").write_bytes(bytes(PIXEL) * (640 * 480))
        write_marker(documents, "camera")
        status, _ = wait_for(
            documents, "known BGRA replay pixel",
            lambda status, probe: (
                status["camera"].get("delivered", 0) >= 1
                and probe["camera"].get("firstPixelBGRA") == PIXEL
            ), cancelled,
        )
        replay_count = status["camera"]["delivered"]

    write_marker(documents, "camera", b"live")
    write_marker(documents, "audio")
    command = [
        str(media), "live", "--mode", "device" if device_mode else "synthetic",
        "--seconds", "3", "--fps", "5",
        "--output", str(documents / "apploop-live.bgra"),
        "--audio-output", str(documents / "apploop-live.pcm"),
    ]
    if device_mode:
        command.append("--allow-device")
    run(command, "live media host", 60 if device_mode else 15, cancelled, private=device_mode)

    def received_live(status, probe):
        return (
            status["camera"].get("delivered", 0) >= replay_count + 2
            and status["audio"].get("delivered", 0) >= 2
            and probe["camera"].get("received", 0) >= replay_count + 2
            and probe["audio"].get("received", 0) >= 2
            and probe["camera"].get("width") == 640
            and probe["camera"].get("height") == 480
            and probe["audio"].get("sampleRate") == 16000
            and (device_mode or abs(probe["audio"].get("toneHz", 0) - 440) <= 10)
        )

    _, probe = wait_for(documents, "live video and PCM receipts", received_live, cancelled)
    return probe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", action="store_true", help="use the local Mac camera and microphone")
    parser.add_argument("--allow-device", action="store_true", help="explicitly consent to local device capture")
    args = parser.parse_args()
    if args.device != args.allow_device:
        parser.error("physical capture requires both --device and --allow-device")

    sys.path.insert(0, str(ROOT))
    try:
        from apploop.device import Device, DeviceError
    except ModuleNotFoundError as exc:
        parser.error(f"use this verifier from the AppLoop checkout ({exc})")

    interrupted = False

    def cancel(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, cancel)

    try:
        with tempfile.TemporaryDirectory(prefix="apploop-media-check-") as directory:
            work = Path(directory)
            media, dylib, fixture = (work / name for name in ("media", "camera.dylib", "AudioProbe.app"))
            for script, product in (
                (ROOT / "providers/media/build.sh", media),
                (PROVIDER / "build.sh", dylib),
                (PROVIDER / "tests/build-audio-probe.sh", fixture),
            ):
                run(["/bin/bash", str(script), str(product)], f"build {product.name}", 120, lambda: interrupted)

            simulator = Device(work, cancelled=lambda: interrupted)
            try:
                with simulator:
                    documents = simulator.install(fixture, BUNDLE)
                    env = {
                        "APPLOOP_CAMERA": "1", "APPLOOP_AUDIO": "1",
                        "APPLOOP_TARGET_BUNDLE": BUNDLE,
                    }
                    if args.device:
                        env["APPLOOP_PRIVATE_MEDIA"] = "1"
                    try:
                        simulator.launch(BUNDLE, env, [dylib])
                        probe = verify(documents, media, args.device, lambda: interrupted)
                    finally:
                        if args.device:
                            # This Documents directory belongs to the probe we
                            # installed into the disposable simulator above.
                            shutil.rmtree(documents)
            finally:
                if simulator.cleanup != "complete":
                    print("Could not delete the disposable simulator", file=sys.stderr)
            if simulator.cleanup != "complete":
                return 1
    except (DeviceError, InterruptedError, OSError, RuntimeError) as exc:
        print(f"Media verification failed: {exc}", file=sys.stderr)
        return 130 if interrupted else 1

    print(f"PASS camera and audio delegates, "
          f"{probe['camera']['received']} video samples and {probe['audio']['received']} audio packets")
    if not args.device:
        print(f"PASS known BGRA replay pixel and synthetic {probe['audio']['toneHz']:.1f} Hz PCM")
    return 0


if __name__ == "__main__":
    sys.exit(main())

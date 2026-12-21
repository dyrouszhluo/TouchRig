#!/usr/bin/env python3
"""Exercise the system photo picker on a disposable iOS Simulator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import uuid

from marker_codec import generate_marked_png, make_marker

LAB = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB.parents[1]))
from apploop.device import Device


def run(output: Path) -> None:
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix="apploop-picker-") as temp:
        work = Path(temp)
        marker = make_marker(uuid.uuid4().hex)
        photo = generate_marked_png(marker, work / f"photo_{marker}.png")
        (output / "expected-marker.txt").write_text(f"{marker}\n", encoding="utf-8")

        project = [
            "xcodebuild", "-project", str(LAB / "PickerUI.xcodeproj"),
            "-scheme", "PickerUI", "-derivedDataPath", str(work / "DerivedData"),
        ]
        with (output / "build.log").open("w") as log:
            subprocess.run(
                [*project, "-destination", "generic/platform=iOS Simulator", "build-for-testing"],
                stdout=log, stderr=subprocess.STDOUT, check=True, timeout=180,
            )

        lease = Device(output)
        try:
            with lease as device:
                subprocess.run(
                    ["xcrun", "simctl", "addmedia", device.udid, str(photo)],
                    check=True, timeout=30,
                )
                with (output / "test.log").open("w") as log:
                    subprocess.run(
                        [
                            *project, "-destination", f"platform=iOS Simulator,id={device.udid}",
                            "-parallel-testing-enabled", "NO", "-testLanguage", "en", "-testRegion", "US",
                            "-resultBundlePath", str(output / "PickerUI.xcresult"), "test-without-building",
                        ],
                        stdout=log, stderr=subprocess.STDOUT, check=True, timeout=180,
                    )
                container = subprocess.check_output(
                    ["xcrun", "simctl", "get_app_container", device.udid, "dev.apploop.p06.pickerprobe", "data"],
                    text=True, timeout=30,
                ).strip()
                report = (Path(container) / "Documents" / "picker.json").read_bytes()
                (output / "picker.json").write_bytes(report)
        finally:
            (output / "cleanup.txt").write_text(f"{lease.cleanup}\n", encoding="utf-8")

        if lease.cleanup != "complete":
            raise RuntimeError("Disposable simulator cleanup failed. See the device journal in the evidence directory.")

        expected = [
            {"action": "Cancelled", "resultCount": 0, "selectedMarkers": [], "directLibraryAuth": "notDetermined"},
            {"action": "Selected", "resultCount": 1, "selectedMarkers": [marker], "directLibraryAuth": "notDetermined"},
        ]
        events = json.loads(report)
        if events != expected:
            raise RuntimeError(f"Expected picker events {expected}, got {events}")
        print(json.dumps(events, indent=2))


def interrupted(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence_dir", type=Path, help="Path to a new directory for test evidence")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    try:
        run(args.evidence_dir.resolve())
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        parser.exit(1, f"{error}\nEvidence directory: {args.evidence_dir}\n")

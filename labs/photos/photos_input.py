#!/usr/bin/env python3
"""Input v1 implementation for P06 (Photos import & picker).

Conforms to Input v1 (prepare, start, stop) returning deliveryLayer,
subscriptionState, and counts. Supports:
- stub: offline in-memory backend for fast unit/contract verification.
- simulator: disposable iOS Simulator backend using `xcrun simctl addmedia`
  and a minimal zero-dependency UIKit/PhotosUI probe app.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from marker_codec import decode_marked_png, generate_marked_png, make_marker

LAB_DIR = Path(__file__).resolve().parent
PROBE_SRC = LAB_DIR / "ios_probe" / "PhotosProbeApp.swift"
VIDEO_GEN_SRC = LAB_DIR / "generate_video.swift"
BUNDLE_ID = "dev.apploop.p06.photosprobe"


@dataclass
class PhotosInputConfig:
    backend: str = "stub"  # "stub" | "simulator"
    photo_seed: str = "p06-photo-default"
    video_seed: str = "p06-video-default"
    direct_library_auth: str = "notDetermined"  # used by stub backend
    device_type: str = "com.apple.CoreSimulator.SimDeviceType.iPhone-16"
    runtime: Optional[str] = None  # auto-detected latest iOS runtime if None


class PhotosInputV1:
    """Input v1 provider for iOS Simulator Photos import & selection."""

    def __init__(self, config: Optional[PhotosInputConfig] = None) -> None:
        self.config = config or PhotosInputConfig()
        self._state = "idle"  # idle | prepared | started | stopped
        self._workdir: Optional[Path] = None
        self._udid: Optional[str] = None
        self._photo_marker: str = ""
        self._video_marker: str = ""
        self._photo_path: Optional[Path] = None
        self._video_path: Optional[Path] = None
        self._app_bundle: Optional[Path] = None

        # Stub-only isolated album state (never touches external/existing albums)
        self._existing_album: List[Dict[str, str]] = [
            {"id": "existing-001", "marker": "00000000", "kind": "photo"}
        ]
        self._disposable_album: List[Dict[str, str]] = []
        self._selection_result: Optional[Dict[str, Any]] = None

        self._counts: Dict[str, int] = {
            "imported": 0,
            "selected": 0,
            "cancelled": 0,
            "errors": 0,
        }
        self._direct_auth_records: List[Dict[str, Any]] = []

    def _status_payload(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        layer = (
            "simctl.addmedia+PHPicker/PhotoKit"
            if self.config.backend == "simulator"
            else "stub.photos"
        )
        payload: Dict[str, Any] = {
            "inputVersion": "v1",
            "deliveryLayer": layer,
            "subscriptionState": self._state,
            "counts": dict(self._counts),
            "expectedMarkers": {
                "photo": self._photo_marker,
                "video": self._video_marker,
            },
            "directLibraryAuthRecords": list(self._direct_auth_records),
        }
        if extra:
            payload.update(extra)
        return payload

    def prepare(self) -> Dict[str, Any]:
        if self._state not in ("idle", "stopped"):
            raise RuntimeError(f"Cannot prepare from state: {self._state}")

        self._workdir = Path(tempfile.mkdtemp(prefix="apploop-p06-"))
        self._photo_marker = make_marker(self.config.photo_seed)
        self._video_marker = make_marker(self.config.video_seed)
        self._photo_path = generate_marked_png(
            self._photo_marker, self._workdir / f"photo_{self._photo_marker}.png"
        )
        self._counts = {"imported": 0, "selected": 0, "cancelled": 0, "errors": 0}
        self._direct_auth_records = []
        self._selection_result = None

        if self.config.backend == "stub":
            self._video_path = self._workdir / f"video_{self._video_marker}.mp4"
            self._video_path.write_bytes(f"STUB_MP4:{self._video_marker}".encode("ascii"))
            self._disposable_album = []
            self._state = "prepared"
            return self._status_payload()

        if self.config.backend == "simulator":
            self._video_path = self._workdir / f"video_{self._video_marker}.mp4"
            self._run(["swift", str(VIDEO_GEN_SRC), self._video_marker, str(self._video_path)])
            self._app_bundle = self._build_ios_probe(self._workdir)
            runtime = self.config.runtime or self._detect_ios_runtime()
            sim_name = f"AppLoop-P06-{uuid.uuid4().hex[:8]}"
            out = self._run(
                ["xcrun", "simctl", "create", sim_name, self.config.device_type, runtime]
            )
            self._udid = out.strip().splitlines()[-1].strip()
            self._run(["xcrun", "simctl", "boot", self._udid])
            self._run(["xcrun", "simctl", "bootstatus", self._udid, "-b"])
            self._state = "prepared"
            return self._status_payload({"disposableSimCreated": True})

        raise ValueError(f"Unsupported backend: {self.config.backend}")

    def start(self) -> Dict[str, Any]:
        if self._state != "prepared":
            raise RuntimeError(f"Cannot start from state: {self._state}")

        if self.config.backend == "stub":
            assert self._photo_path is not None and self._video_path is not None
            decoded_photo = decode_marked_png(self._photo_path)
            self._disposable_album.append(
                {"id": "disp-photo", "marker": decoded_photo, "kind": "photo"}
            )
            self._disposable_album.append(
                {"id": "disp-video", "marker": self._video_marker, "kind": "video"}
            )
            self._counts["imported"] = 2
            self._direct_auth_records.append(
                {
                    "status": self.config.direct_library_auth,
                    "directReadAllowed": self.config.direct_library_auth
                    in ("authorized", "limited"),
                }
            )
            self._state = "started"
            return self._status_payload(
                {
                    "existingAlbumUntouched": self._existing_album[0]["marker"] == "00000000"
                    and len(self._existing_album) == 1
                }
            )

        # Simulator backend
        assert self._udid and self._photo_path and self._video_path and self._app_bundle
        self._run(
            ["xcrun", "simctl", "addmedia", self._udid, str(self._photo_path), str(self._video_path)]
        )
        self._counts["imported"] = 2
        # Brief wait for photosd indexing on freshly booted simulator
        time.sleep(2.0)

        self._run(["xcrun", "simctl", "install", self._udid, str(self._app_bundle)])

        # Pass 1: default (notDetermined) direct PhotoKit permission
        report_undetermined = self._launch_and_collect_probe()
        self._direct_auth_records.append(
            {
                "phase": "before_grant",
                "status": report_undetermined.get("directLibraryAuth"),
                "directAssetCount": report_undetermined.get("directAssetCount"),
                "pickerPresented": report_undetermined.get("pickerPresented"),
                "pickerCancelCount": report_undetermined.get("pickerCancelCount"),
                "pickerResultWrittenOnCancel": report_undetermined.get(
                    "pickerResultWrittenOnCancel"
                ),
            }
        )
        if report_undetermined.get("pickerCancelCount", 0) > 0:
            self._counts["cancelled"] += int(report_undetermined["pickerCancelCount"])

        # Pass 2: grant photos privacy on disposable simulator only to verify imported media readback
        self._run(["xcrun", "simctl", "privacy", self._udid, "grant", "photos", BUNDLE_ID])
        report_authorized = self._launch_and_collect_probe()
        self._direct_auth_records.append(
            {
                "phase": "after_grant",
                "status": report_authorized.get("directLibraryAuth"),
                "directAssetCount": report_authorized.get("directAssetCount"),
                "directPhotoMarkers": report_authorized.get("directPhotoMarkers", []),
                "directVideoMarkers": report_authorized.get("directVideoMarkers", []),
                "pickerPresented": report_authorized.get("pickerPresented"),
            }
        )
        if self._photo_marker in report_authorized.get("directPhotoMarkers", []):
            self._counts["selected"] += 1
        if self._video_marker in report_authorized.get("directVideoMarkers", []):
            self._counts["selected"] += 1

        self._state = "started"
        return self._status_payload(
            {
                "probeBeforeGrant": report_undetermined,
                "probeAfterGrant": report_authorized,
            }
        )

    # Stub picker interaction helpers for deterministic unit tests
    def stub_pick(self, kind: str) -> Dict[str, Any]:
        if self.config.backend != "stub" or self._state != "started":
            raise RuntimeError("stub_pick requires started stub backend")
        for item in self._disposable_album:
            if item["kind"] == kind:
                self._selection_result = {"kind": kind, "marker": item["marker"]}
                self._counts["selected"] += 1
                return dict(self._selection_result)
        self._counts["errors"] += 1
        raise LookupError(f"No media of kind={kind} in disposable album")

    def stub_cancel_picker(self) -> Optional[Dict[str, Any]]:
        if self.config.backend != "stub" or self._state != "started":
            raise RuntimeError("stub_cancel_picker requires started stub backend")
        self._counts["cancelled"] += 1
        # Cancel must NOT overwrite or write a selection result
        return self._selection_result

    def stop(self) -> Dict[str, Any]:
        sim_deleted = False
        if self._udid:
            try:
                subprocess.run(
                    ["xcrun", "simctl", "shutdown", self._udid],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                subprocess.run(
                    ["xcrun", "simctl", "delete", self._udid],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                sim_deleted = True
            finally:
                self._udid = None

        if self._workdir and self._workdir.exists():
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None

        self._state = "stopped"
        return self._status_payload({"disposableSimDeleted": sim_deleted})

    def _run(self, cmd: List[str], timeout: float = 90.0) -> str:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
                f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
        return proc.stdout

    def _detect_ios_runtime(self) -> str:
        out = self._run(["xcrun", "simctl", "list", "runtimes", "available", "-j"])
        data = json.loads(out)
        ios_runtimes = [
            r
            for r in data.get("runtimes", [])
            if r.get("isAvailable") and "iOS" in r.get("name", "")
        ]
        if not ios_runtimes:
            raise RuntimeError("No available iOS simulator runtime found")
        # Prefer standard iOS runtime (non-device-specific suffix) with highest version
        ios_runtimes.sort(
            key=lambda r: (
                "iPhone" not in r.get("identifier", ""),
                r.get("version", ""),
            )
        )
        return ios_runtimes[-1]["identifier"]

    def _build_ios_probe(self, workdir: Path) -> Path:
        app_dir = workdir / "PhotosProbe.app"
        app_dir.mkdir(parents=True, exist_ok=True)
        binary = app_dir / "PhotosProbe"
        arch = os.uname().machine
        target = f"{arch}-apple-ios17.0-simulator"
        self._run(
            [
                "xcrun",
                "-sdk",
                "iphonesimulator",
                "swiftc",
                "-target",
                target,
                "-parse-as-library",
                str(PROBE_SRC),
                "-o",
                str(binary),
            ]
        )
        info = {
            "CFBundleDevelopmentRegion": "en",
            "CFBundleExecutable": "PhotosProbe",
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": "PhotosProbe",
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": "1.0",
            "CFBundleVersion": "1",
            "LSRequiresIPhoneOS": True,
            "NSPhotoLibraryUsageDescription": "P06 probe reads imported test markers.",
            "UILaunchScreen": {},
            "UIApplicationSceneManifest": {"UISceneConfigurations": {}},
        }
        with (app_dir / "Info.plist").open("wb") as f:
            plistlib.dump(info, f)
        self._run(["codesign", "--force", "--sign", "-", str(app_dir)])
        return app_dir

    def _launch_and_collect_probe(self, timeout_s: float = 20.0) -> Dict[str, Any]:
        assert self._udid is not None
        # Terminate if already running
        subprocess.run(
            ["xcrun", "simctl", "terminate", self._udid, BUNDLE_ID],
            capture_output=True,
            check=False,
        )
        # Clear any previous report
        container = self._run(
            ["xcrun", "simctl", "get_app_container", self._udid, BUNDLE_ID, "data"]
        ).strip()
        report_path = Path(container) / "Documents" / "probe_report.json"
        if report_path.exists():
            report_path.unlink()

        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                self._run(["xcrun", "simctl", "launch", self._udid, BUNDLE_ID])
                last_err = None
                break
            except RuntimeError as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(2.0)
        if last_err is not None:
            raise last_err

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if report_path.exists() and report_path.stat().st_size > 0:
                return json.loads(report_path.read_text(encoding="utf-8"))
            time.sleep(0.25)
        raise TimeoutError(f"Timed out waiting for probe report at {report_path}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="P06 Photos Input v1 runner")
    parser.add_argument("--backend", choices=["stub", "simulator"], default="stub")
    args = parser.parse_args()

    provider = PhotosInputV1(PhotosInputConfig(backend=args.backend))
    try:
        prep = provider.prepare()
        started = provider.start()
        print(json.dumps({"prepare": prep, "start": started}, indent=2))
    finally:
        stopped = provider.stop()
        print(json.dumps({"stop": stopped}, indent=2))

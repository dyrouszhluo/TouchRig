#!/usr/bin/env python3
"""Unit and optional live-simulator tests for P06 (labs/photos)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from marker_codec import decode_marked_png, generate_marked_png, make_marker
from photos_input import PhotosInputConfig, PhotosInputV1


class TestMarkerCodec(unittest.TestCase):
    def test_png_marker_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p06-codec-") as tmp:
            for seed in ("photo-alpha", "photo-beta", "0123456789"):
                marker = make_marker(seed)
                out = generate_marked_png(marker, Path(tmp) / f"{marker}.png")
                self.assertEqual(decode_marked_png(out), marker)

    def test_invalid_marker_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p06-codec-") as tmp:
            with self.assertRaises(ValueError):
                generate_marked_png("BAD", Path(tmp) / "bad.png")


class TestPhotosInputV1Stub(unittest.TestCase):
    def test_lifecycle_pick_and_isolation(self) -> None:
        provider = PhotosInputV1(
            PhotosInputConfig(
                backend="stub",
                photo_seed="unit-photo-1",
                video_seed="unit-video-1",
                direct_library_auth="denied",
            )
        )
        try:
            prep = provider.prepare()
            self.assertEqual(prep["inputVersion"], "v1")
            self.assertEqual(prep["subscriptionState"], "prepared")
            self.assertIn("deliveryLayer", prep)

            started = provider.start()
            self.assertEqual(started["subscriptionState"], "started")
            self.assertEqual(started["counts"]["imported"], 2)
            self.assertTrue(started["existingAlbumUntouched"])

            # Direct library permission recorded separately
            self.assertEqual(started["directLibraryAuthRecords"][0]["status"], "denied")
            self.assertFalse(started["directLibraryAuthRecords"][0]["directReadAllowed"])

            # Picker reads back unique markers for photo and video
            picked_photo = provider.stub_pick("photo")
            self.assertEqual(picked_photo["marker"], started["expectedMarkers"]["photo"])

            picked_video = provider.stub_pick("video")
            self.assertEqual(picked_video["marker"], started["expectedMarkers"]["video"])
        finally:
            stopped = provider.stop()
            self.assertEqual(stopped["subscriptionState"], "stopped")
            self.assertEqual(stopped["counts"]["selected"], 2)
            self.assertEqual(stopped["counts"]["cancelled"], 0)

    def test_cancel_writes_no_result(self) -> None:
        provider = PhotosInputV1(PhotosInputConfig(backend="stub"))
        try:
            provider.prepare()
            provider.start()
            result = provider.stub_cancel_picker()
            self.assertIsNone(result)
        finally:
            stopped = provider.stop()
            self.assertEqual(stopped["counts"]["selected"], 0)
            self.assertEqual(stopped["counts"]["cancelled"], 1)

    def test_direct_library_auth_states_recorded(self) -> None:
        for state, expected_allowed in (
            ("notDetermined", False),
            ("denied", False),
            ("limited", True),
            ("authorized", True),
        ):
            provider = PhotosInputV1(
                PhotosInputConfig(backend="stub", direct_library_auth=state)
            )
            try:
                provider.prepare()
                started = provider.start()
                rec = started["directLibraryAuthRecords"][0]
                self.assertEqual(rec["status"], state)
                self.assertEqual(rec["directReadAllowed"], expected_allowed)
            finally:
                provider.stop()


@unittest.skipUnless(
    os.environ.get("APPLOOP_P06_LIVE_SIM") == "1",
    "Set APPLOOP_P06_LIVE_SIM=1 to run disposable iOS Simulator E2E test",
)
class TestPhotosInputV1LiveSimulator(unittest.TestCase):
    def test_disposable_simulator_import_auth_and_readback(self) -> None:
        provider = PhotosInputV1(
            PhotosInputConfig(
                backend="simulator",
                photo_seed="live-sim-photo-p06",
                video_seed="live-sim-video-p06",
            )
        )
        try:
            prep = provider.prepare()
            self.assertTrue(prep["disposableSimCreated"])
            self.assertEqual(prep["subscriptionState"], "prepared")

            started = provider.start()
            self.assertEqual(started["subscriptionState"], "started")
            self.assertEqual(started["counts"]["imported"], 2)

            before = started["probeBeforeGrant"]
            self.assertEqual(before["directLibraryAuth"], "notDetermined")
            self.assertEqual(before["directAssetCount"], 0)
            self.assertTrue(before["pickerPresented"])
            self.assertEqual(before["pickerCancelCount"], 1)
            self.assertFalse(before["pickerResultWrittenOnCancel"])

            after = started["probeAfterGrant"]
            self.assertEqual(after["directLibraryAuth"], "authorized")
            self.assertIn(started["expectedMarkers"]["photo"], after["directPhotoMarkers"])
            self.assertIn(started["expectedMarkers"]["video"], after["directVideoMarkers"])
            self.assertEqual(started["counts"]["selected"], 2)
        finally:
            stopped = provider.stop()
            self.assertTrue(stopped["disposableSimDeleted"])
            self.assertEqual(stopped["subscriptionState"], "stopped")


if __name__ == "__main__":
    unittest.main(verbosity=2)

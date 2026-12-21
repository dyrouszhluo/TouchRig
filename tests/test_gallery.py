"""Offline deterministic unit tests for apploop.gallery."""

import hashlib
import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apploop import gallery
from apploop.session_protocol import SessionError

VALID_UDID = "12345678-1234-5678-9abc-def012345678"


def _fake_jpeg() -> bytes:
    # Minimal valid JPEG SOI + APP0 + EOI
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _fake_mp4() -> bytes:
    # Minimal ISO BMFF ftyp box with major brand 'isom'
    return struct.pack(">I", 20) + b"ftypisom\x00\x00\x02\x00isom"


def _fake_mov() -> bytes:
    # Minimal QuickTime ftyp box with major brand 'qt  '
    return struct.pack(">I", 20) + b"ftypqt  \x00\x00\x00\x00qt  "


class TestGalleryValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="apploop-gallery-test-", dir="/tmp")
        self.project = Path(self._tmp.name)
        self.media_dir = self.project / "apploop" / "media"
        self.media_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _ok_runner(self, recorded):
        def _run(cmd, **kwargs):
            recorded.append(list(cmd))
            # Verify staged file exists during simctl invocation
            if cmd[:3] == ["xcrun", "simctl", "addmedia"]:
                staged = Path(cmd[4])
                self.assertTrue(staged.is_file())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _run

    def test_udid_rejects_booted_all_and_non_uuid(self) -> None:
        for bad in ("booted", "BOOTED", "all", "ALL", "", "not-a-uuid", "12345678-1234-5678-9abc-def01234567g"):
            with self.assertRaises(SessionError) as ctx:
                gallery.import_media(bad, self.project, "@sample", runner=self._ok_runner([]))
            self.assertEqual(ctx.exception.code, "INVALID_UDID")
            self.assertNotIn(str(self.project), str(ctx.exception))

    def test_sample_png_is_deterministic_and_imports(self) -> None:
        png1 = gallery.generate_sample_png()
        png2 = gallery.generate_sample_png()
        self.assertEqual(png1, png2)
        self.assertTrue(png1.startswith(b"\x89PNG\r\n\x1a\n"))

        recorded = []
        result = gallery.import_media(VALID_UDID, self.project, "@sample", runner=self._ok_runner(recorded))
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][:4], ["xcrun", "simctl", "addmedia", VALID_UDID.upper()])
        self.assertTrue(recorded[0][4].endswith(".png"))
        self.assertEqual(result["digest"], hashlib.sha256(png1).hexdigest())
        self.assertEqual(result["type"], "image")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["layer"], "simctl-addmedia")
        self.assertEqual(result["format"], "png")
        self.assertEqual(result["mime"], "image/png")
        self.assertEqual(result["asset"], "@sample")
        self.assertTrue(result["synthetic"])
        self.assertFalse(result["uiSelected"])

    def test_project_assets_png_jpeg_mp4_mov(self) -> None:
        fixtures = [
            ("marker.png", gallery.generate_sample_png(), "image", "png", "image/png"),
            ("nested/photo.jpg", _fake_jpeg(), "image", "jpeg", "image/jpeg"),
            ("clip.mp4", _fake_mp4(), "video", "mp4", "video/mp4"),
            ("clip.mov", _fake_mov(), "video", "mov", "video/quicktime"),
        ]
        for rel, payload, expected_type, expected_fmt, expected_mime in fixtures:
            path = self.media_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

            recorded = []
            res = gallery.import_media(VALID_UDID, self.project, rel, runner=self._ok_runner(recorded))
            self.assertEqual(res["digest"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(res["type"], expected_type)
            self.assertEqual(res["format"], expected_fmt)
            self.assertEqual(res["mime"], expected_mime)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["layer"], "simctl-addmedia")
            self.assertFalse(res["synthetic"])
            self.assertFalse(res["uiSelected"])

    def test_rejects_traversal_and_absolute_paths(self) -> None:
        outside = self.project / "secret.png"
        outside.write_bytes(gallery.generate_sample_png())
        for bad in ("../secret.png", "../../etc/passwd", str(outside), "/tmp/a.png", "a/../b.png", "sub\\a.png"):
            with self.assertRaises(SessionError) as ctx:
                gallery.import_media(VALID_UDID, self.project, bad, runner=self._ok_runner([]))
            self.assertEqual(ctx.exception.code, "INVALID_ASSET")
            self.assertNotIn(str(self.project), str(ctx.exception))

    def test_rejects_symlink_file_and_symlink_dir(self) -> None:
        real = self.project / "outside.png"
        real.write_bytes(gallery.generate_sample_png())
        link = self.media_dir / "link.png"
        os.symlink(real, link)

        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "link.png", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "UNSAFE_ASSET")
        self.assertNotIn(str(self.project), str(ctx.exception))

        # Symlinked subdirectory
        real_dir = self.project / "real_dir"
        real_dir.mkdir()
        (real_dir / "pic.png").write_bytes(gallery.generate_sample_png())
        os.symlink(real_dir, self.media_dir / "linked_dir")

        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "linked_dir/pic.png", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "UNSAFE_ASSET")

    def test_rejects_hardlink(self) -> None:
        original = self.project / "orig.png"
        original.write_bytes(gallery.generate_sample_png())
        hard = self.media_dir / "hard.png"
        os.link(original, hard)

        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "hard.png", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "UNSAFE_ASSET")

    def test_rejects_mismatched_header_and_unsupported_ext(self) -> None:
        # JPEG bytes with .png extension
        (self.media_dir / "fake.png").write_bytes(_fake_jpeg())
        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "fake.png", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_MEDIA")

        # Unsupported extension
        (self.media_dir / "note.txt").write_bytes(b"hello")
        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "note.txt", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_MEDIA")

    def test_rejects_over_30mb(self) -> None:
        big = self.media_dir / "big.png"
        with open(big, "wb") as handle:
            handle.write(gallery.generate_sample_png())
            handle.truncate(gallery.MAX_MEDIA_BYTES + 1)

        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "big.png", runner=self._ok_runner([]))
        self.assertEqual(ctx.exception.code, "ASSET_TOO_LARGE")

    def test_simctl_failure_does_not_leak_stderr_or_paths(self) -> None:
        def failing_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=f"Private failure at {self.project}/secret"
            )

        with self.assertRaises(SessionError) as ctx:
            gallery.import_media(VALID_UDID, self.project, "@sample", runner=failing_runner)
        self.assertEqual(ctx.exception.code, "SIMCTL_FAILED")
        self.assertNotIn(str(self.project), str(ctx.exception))
        self.assertNotIn("Private failure", str(ctx.exception))

    def test_bundled_movie_needs_no_compiler(self):
        calls = []
        def fake(cmd, **kwargs):
            calls.append(cmd[:3])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        res = gallery.import_media(VALID_UDID, self.project, "@movie", runner=fake)
        self.assertEqual(res["digest"], gallery._MOVIE_SHA256)
        self.assertEqual(calls, [["xcrun", "simctl", "addmedia"]])

    def test_synthetic_movie_import_with_fake_runner(self) -> None:
        mp4_bytes = _fake_mp4()
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            if "-o" in cmd:
                # Fake swiftc compile
                exe = Path(cmd[cmd.index("-o") + 1])
                exe.write_bytes(b"#!/bin/sh\n")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if len(cmd) == 2 and cmd[1].endswith(".mp4"):
                # Fake make_movie invocation
                Path(cmd[1]).write_bytes(mp4_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["xcrun", "simctl", "addmedia"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

        with mock.patch.object(gallery, "_MOVIE", self.project / "not-bundled"), mock.patch("apploop.gallery.shutil.which", return_value="/usr/bin/swiftc"):
            res = gallery.import_media(VALID_UDID, self.project, "@movie", runner=fake_runner)

        self.assertEqual(len(calls), 3)
        self.assertEqual(res["digest"], hashlib.sha256(mp4_bytes).hexdigest())
        self.assertEqual(res["type"], "video")
        self.assertEqual(res["format"], "mp4")
        self.assertEqual(res["mime"], "video/mp4")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["layer"], "simctl-addmedia")
        self.assertTrue(res["synthetic"])
        self.assertFalse(res["uiSelected"])

    def test_list_assets_filters_ineligible_and_includes_synthetics(self) -> None:
        (self.media_dir / "a.png").write_bytes(gallery.generate_sample_png())
        (self.media_dir / "sub").mkdir()
        (self.media_dir / "sub" / "b.mov").write_bytes(_fake_mov())
        (self.media_dir / "bad_header.png").write_bytes(b"not a png")
        (self.media_dir / "ignored.txt").write_bytes(b"text")

        # Symlink should be excluded
        outside = self.project / "ext.png"
        outside.write_bytes(gallery.generate_sample_png())
        os.symlink(outside, self.media_dir / "sym.png")

        # Hardlink should be excluded
        os.link(outside, self.media_dir / "hard.png")

        with mock.patch("apploop.gallery.movie_supported", return_value=True):
            assets = gallery.list_assets(self.project)
        self.assertEqual(assets, ["@sample", "@movie", "a.png", "sub/b.mov"])

        with mock.patch("apploop.gallery.movie_supported", return_value=False):
            assets_no_movie = gallery.list_assets(self.project)
        self.assertEqual(assets_no_movie, ["@sample", "a.png", "sub/b.mov"])

    def test_list_assets_missing_media_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="apploop-empty-", dir="/tmp") as empty_dir:
            with mock.patch("apploop.gallery.movie_supported", return_value=False):
                self.assertEqual(gallery.list_assets(Path(empty_dir)), ["@sample"])


if __name__ == "__main__":
    unittest.main()

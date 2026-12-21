import json
import pathlib
import struct
import subprocess
import tempfile
import unittest
import wave
import zlib


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BUILD_SH = REPO_ROOT / "providers" / "media" / "build.sh"
FRAME_BYTES = 640 * 480 * 4


def _make_minimal_png(path: pathlib.Path, rgb=(30, 120, 210)) -> None:
    """Write a valid 2x2 RGB PNG using only Python stdlib."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    w, h = 2, 2
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * w
    idat = zlib.compress(row * h)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    path.write_bytes(png)


class TestMediaHost(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="apploop-media-test-", dir="/tmp")
        cls.tmp = pathlib.Path(cls._tmp.name)
        cls.exe = cls.tmp / "apploop-media"
        res = subprocess.run(
            [str(BUILD_SH), str(cls.exe)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise AssertionError(f"build.sh failed ({res.returncode}): {res.stderr}")
        cls.build_stderr = res.stderr

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_embedded_info_plist_usage_descriptions(self) -> None:
        res = subprocess.run(
            ["otool", "-P", str(self.exe)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("NSCameraUsageDescription", res.stdout)
        self.assertIn("NSMicrophoneUsageDescription", res.stdout)

    def test_generate_qr_and_decode_roundtrip(self) -> None:
        out = self.tmp / "qr.bgra"
        subprocess.run(
            [str(self.exe), "generate", "--code", "apploop-qr-42", "--output", str(out)],
            check=True,
        )
        self.assertEqual(out.stat().st_size, FRAME_BYTES)

        dec = subprocess.run(
            [str(self.exe), "decode", "--input", str(out)],
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(dec.stdout)
        self.assertEqual(payload["codes"], ["apploop-qr-42"])

    def test_generate_blank_frame(self) -> None:
        out = self.tmp / "blank.bgra"
        subprocess.run(
            [str(self.exe), "generate", "--code", "-", "--output", str(out)],
            check=True,
        )
        raw = out.read_bytes()
        self.assertEqual(len(raw), FRAME_BYTES)
        # Uniform gray (240, 240, 240, 255)
        self.assertEqual(raw[:4], bytes([240, 240, 240, 255]))
        self.assertEqual(raw[-4:], bytes([240, 240, 240, 255]))

        dec = subprocess.run(
            [str(self.exe), "decode", "--input", str(out)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(dec.stdout)["codes"], [])

    def test_synthetic_audio_wav_and_pcm(self) -> None:
        wav_path = self.tmp / "tone.wav"
        subprocess.run(
            [str(self.exe), "audio", "--output", str(wav_path), "--seconds", "0.5", "--freq", "440"],
            check=True,
        )
        with wave.open(str(wav_path), "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), 16000)
            self.assertEqual(w.getnframes(), 8000)
            frames = w.readframes(8000)
            self.assertTrue(any(b != 0 for b in frames))

        pcm_path = self.tmp / "tone.pcm"
        subprocess.run(
            [str(self.exe), "audio", "--output", str(pcm_path), "--seconds", "0.25"],
            check=True,
        )
        self.assertEqual(pcm_path.stat().st_size, 16000 // 4 * 2)

    def test_convert_still_image(self) -> None:
        png_path = self.tmp / "sample.png"
        out_path = self.tmp / "still.bgra"
        _make_minimal_png(png_path, rgb=(30, 120, 210))
        subprocess.run(
            [str(self.exe), "convert", "--input", str(png_path), "--output", str(out_path)],
            check=True,
        )
        raw = out_path.read_bytes()
        self.assertEqual(len(raw), FRAME_BYTES)
        # Center pixel should be non-black (BGRA near 210, 120, 30, 255)
        center_offset = (240 * 640 + 320) * 4
        b, g, r, a = raw[center_offset : center_offset + 4]
        self.assertEqual(a, 255)
        self.assertGreater(b, 150)
        self.assertLess(r, 80)

    def test_live_synthetic_stream(self) -> None:
        live_dir = self.tmp / "live"
        live_dir.mkdir()
        bgra_path = live_dir / "apploop-live.bgra"
        pcm_path = live_dir / "apploop-live.pcm"

        subprocess.run(
            [
                str(self.exe),
                "live",
                "--output",
                str(bgra_path),
                "--seconds",
                "0.4",
                "--fps",
                "5",
                "--prefix",
                "ts-test",
            ],
            check=True,
        )
        self.assertEqual(bgra_path.stat().st_size, FRAME_BYTES)
        self.assertTrue(pcm_path.exists())
        self.assertGreater(pcm_path.stat().st_size, 0)
        self.assertEqual(pcm_path.stat().st_size % 2, 0)

        dec = subprocess.run(
            [str(self.exe), "decode", "--input", str(bgra_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        codes = json.loads(dec.stdout)["codes"]
        self.assertEqual(len(codes), 1)
        self.assertTrue(codes[0].startswith("ts-test:"))

    def test_live_device_mode_requires_explicit_flag(self) -> None:
        res = subprocess.run(
            [
                str(self.exe),
                "live",
                "--mode",
                "device",
                "--output",
                str(self.tmp / "nope.bgra"),
                "--seconds",
                "1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("--allow-device", res.stderr)


if __name__ == "__main__":
    unittest.main()

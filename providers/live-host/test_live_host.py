import json
import math
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile
import time
import unittest


HOST = Path(__file__).resolve().parent
VIDEO_BYTES = 640 * 480 * 4
AUDIO_BYTES = 320 * 2


def records(data):
    while data:
        assert len(data) >= 5
        track, length = struct.unpack_from(">cI", data)
        assert track in (b"V", b"A")
        assert length == (VIDEO_BYTES if track == b"V" else AUDIO_BYTES)
        assert len(data) >= 5 + length
        yield track, data[5 : 5 + length]
        data = data[5 + length :]


class LiveHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        output = tempfile.TemporaryDirectory()
        cls.addClassCleanup(output.cleanup)
        cls.exe = Path(output.name) / "apploop-live-host"
        subprocess.run([HOST / "build.sh", cls.exe], check=True, timeout=60)

    def invoke(self, *args):
        return subprocess.run([self.exe, *args], capture_output=True, timeout=8)

    def test_read_only_probe(self):
        result = self.invoke("devices")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        states = json.loads(result.stdout)
        self.assertEqual(set(states), {"camera", "microphone"})
        for state in states.values():
            self.assertEqual(set(state), {"available", "authorization"})
            self.assertIs(type(state["available"]), bool)
            self.assertIn(
                state["authorization"],
                {"authorized", "notDetermined", "denied", "restricted", "unknown"},
            )

    def test_device_requires_opt_in(self):
        for source in ("camera", "microphone"):
            with self.subTest(source=source):
                result = self.invoke("stream", "--" + source, "device", "--seconds", "1")
                self.assertEqual(result.returncode, 3)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(json.loads(result.stderr)["code"], "device_opt_in_required")

    def test_invalid_options_do_not_write_media(self):
        result = self.invoke("stream", "--camera", "synthetic", "--seconds", "nan")
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(json.loads(result.stderr)["code"], "invalid_arguments")

    def test_mixed_synthetic_records(self):
        result = self.invoke(
            "stream", "--camera", "synthetic", "--microphone", "synthetic",
            "--seconds", "0.55", "--fps", "8", "--tone", "1000", "--seed", "-13",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        media = list(records(result.stdout))
        video = [data for track, data in media if track == b"V"]
        audio = [data for track, data in media if track == b"A"]
        self.assertTrue(2 <= len(video) <= 5)
        self.assertNotEqual(video[0], video[1])
        self.assertEqual(video[0][3::4], b"\xff" * (640 * 480))
        self.assertEqual(len(audio), 28)
        samples = struct.unpack("<320h", audio[0])
        self.assertEqual(samples[0], 0)
        self.assertGreater(samples[4], 8100)
        self.assertLess(samples[12], -8100)

    def test_synthetic_audio_catches_up_after_video_pipe_backpressure(self):
        with subprocess.Popen(
            [self.exe, "stream", "--camera", "synthetic", "--microphone", "synthetic",
             "--seconds", "0.4", "--fps", "8", "--tone", "447"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as process:
            # Wait for the producer without reading ahead. On POSIX communicate()
            # reads the descriptor directly and would skip already buffered bytes.
            readable, _, _ = select.select([process.stdout], [], [], 5)
            self.assertTrue(readable, "live host produced no data")
            # The video record cannot fit in the pipe. Pause reads while
            # several audio deadlines elapse, then let the same stream drain.
            time.sleep(0.15)
            stream, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(stderr, b"")
        media = list(records(stream))
        self.assertTrue(any(tag == b"V" for tag, _ in media), "no video backpressure")
        audio = [data for tag, data in media if tag == b"A"]
        self.assertEqual(len(audio), 20)
        for index, data in enumerate(audio):
            first_sample = struct.unpack_from("<h", data)[0]
            expected = int(8191 * math.sin((2 * math.pi * 447 / 16_000) * (index * 320)))
            self.assertEqual(first_sample, expected)

    def test_seed_changes_camera_only_output(self):
        first_frames = []
        for seed in ("0", "1"):
            result = self.invoke(
                "stream", "--camera", "synthetic", "--seconds", "0.05", "--seed", seed
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            media = list(records(result.stdout))
            self.assertEqual([track for track, _ in media], [b"V"])
            first_frames.append(media[0][1])
        self.assertNotEqual(*first_frames)

    def test_sigterm_ends_long_stream(self):
        with subprocess.Popen(
            [self.exe, "stream", "--microphone", "synthetic", "--seconds", "300"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                first = process.stdout.read(5 + AUDIO_BYTES)
                self.assertEqual(len(first), 5 + AUDIO_BYTES)
                process.terminate()
                rest, stderr = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertTrue(all(track == b"A" for track, _ in records(first + rest)))
            finally:
                if process.poll() is None:
                    process.kill()

    def test_reader_close_and_backpressure_terminate(self):
        for close_reader in (True, False):
            with self.subTest(close_reader=close_reader), subprocess.Popen(
                [self.exe, "stream", "--camera", "synthetic", "--seconds", "300"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as process:
                try:
                    if close_reader:
                        process.stdout.close()
                    self.assertEqual(process.wait(timeout=4), 4)
                    error = json.loads(process.stderr.read())
                    self.assertEqual(error["code"], "stdout_failed" if close_reader else "stdout_stalled")
                finally:
                    if process.poll() is None:
                        process.kill()

    def test_closed_consumer_is_detected_before_stream_start(self):
        reader, writer = os.pipe()
        os.close(reader)
        try:
            result = subprocess.run(
                [self.exe, "stream", "--microphone", "synthetic", "--seconds", "1"],
                stdout=writer,
                stderr=subprocess.PIPE,
                timeout=3,
            )
        finally:
            os.close(writer)
        self.assertEqual(result.returncode, 4)
        self.assertEqual(json.loads(result.stderr), {
            "code": "stdout_failed", "message": "The stream consumer closed the output."
        })


if __name__ == "__main__":
    unittest.main()

"""Offline tests for media diagnostics at the public session boundary."""

from pathlib import Path
import unittest

from apploop.live import Relay, _HOST_ERRORS
from apploop.session_protocol import MEDIA_MESSAGES, initial_media, MEDIA_DEFAULTS, safe_media


class MediaDiagnostics(unittest.TestCase):
    def test_known_codes_are_distinct_and_messages_are_local(self):
        codes = (*_HOST_ERRORS, "device_busy", "media_not_ready", "stream_disconnected",
                 "stream_not_connected", "media_not_delivered", "media_receipts_incomplete", "live_host_timeout")
        for code in codes:
            with self.subTest(code=code):
                result = safe_media({"error": {"code": code, "message": "secret device name"}}, {})
                self.assertEqual(result["error"], {"code": code.upper(), "message": MEDIA_MESSAGES[code.upper()]})
                self.assertNotIn("secret", result["error"]["message"])

    def test_routes_are_limited_to_known_video_and_audio_sinks(self):
        route = {"videoLayer": "AVCaptureVideoPreviewLayer", "audioLayer": "AVCaptureAudioDataOutputDelegate"}
        self.assertEqual(safe_media(route, {}), route)
        for invalid in ("unknown", route["audioLayer"], ["AVCaptureVideoPreviewLayer"], None):
            self.assertEqual(safe_media({"videoLayer": invalid}, route), {})
        self.assertEqual(safe_media({"audioLayer": route["videoLayer"]}, route), {})
        self.assertEqual(safe_media({"generation": 2}, route), {"generation": 2})

    def test_regressive_receipt_cannot_overcount_deliveries(self):
        relay = Relay(Path("unused"), Path("unused"))
        relay._media.update(camera="synthetic", videoFrames=3)
        sample = dict(ready=True, received=3, delivered=2, dropped=1, deliveryLayer="AVCaptureVideoPreviewLayer")
        relay._update_counts({"camera": sample})
        relay._update_counts({"camera": {**sample, "dropped": 2, "delivered": 1}})
        result = relay.status()
        self.assertEqual(result["videoLayer"], "AVCaptureVideoPreviewLayer")
        self.assertEqual((result["videoDelivered"], result["videoDropped"]), (2, 1))

    def test_unknown_and_hostile_codes_are_redacted(self):
        for code in ("SECRET_TOKEN", "permission_denied\nsecret", "A" * 64, {}, None, 42):
            with self.subTest(code=code):
                result = safe_media({"error": {"code": code, "message": "secret"}}, {})
                self.assertEqual(result["error"], {"code": "MEDIA_ERROR", "message": MEDIA_MESSAGES["MEDIA_ERROR"]})

    def test_new_generation_clears_previous_error(self):
        relay = Relay(Path("unused"), Path("unused"))
        relay._listener = object()  # No socket or capture is opened.
        relay._media["error"] = {"code": "permission_denied"}
        previous = safe_media(relay._media, initial_media(MEDIA_DEFAULTS))
        relay.start({"camera": "off", "microphone": "off"})
        current = safe_media(relay._media, previous)
        self.assertEqual(current["generation"], previous["generation"] + 1)
        self.assertNotIn("error", current)

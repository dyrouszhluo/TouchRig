"""Regression cases from scanning an actual optimized Swift app."""
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from apploop.delivery_build import scan_directory, scan_name, scan_stream, scan_zip
from apploop.extension_api import Fault
from apploop.reports import redact


class ReleaseContentTests(unittest.TestCase):
    def test_product_names_are_not_bridge_prefixes(self):
        for name in ("AppLoopPencilPad", "AppLoopCameraRoll", "AppLoopRuntimeStats",
                     "com.example.apploop.pencilpad"):
            with self.subTest(name=name):
                scan_name(name + ".app/Info.plist")
                for data in (name.encode(), name.encode("utf-16le"),
                             ("$s16" + name + "C").encode()):
                    self.assertEqual(scan_stream(io.BytesIO(data)), len(data))

    def test_bridge_symbols_switches_and_injection_still_fail(self):
        for marker in (b"AppLoopPencil", b"AppLoopPencilBootstrap", b"AppLoopStartPencil",
                       b"AppLoopPencilPoint", b"$s13AppLoopPencil10SomeSymbol",
                       b"AppLoopGATTPeripheral", b"AppLoopUIBridge", b"AppLoopCamera",
                       b"AppLoopRuntimeBridge", b"AppLoopRuntimeKit", b"AppLoopDebugBridge",
                       b"AppLoopPreviewData", b"APPLOOP_XCUI_PORT", b"APPLOOP_XCUI_TOKEN",
                       b"APPLOOP_PRIVATE_MEDIA", b"APPLOOP_CAPTURE_RECORDING",
                       b"APPLOOP_RUNTIME", b"APPLOOP_PENCIL", b"APPLOOP_SIMULATOR_BRIDGE",
                       b"SIMCTL_CHILD_APPLOOP_FOO", b"DYLD_INSERT_LIBRARIES",
                       b"Ldev/apploop/runtime/android/AndroidRuntimeBridge;"):
            for data in (marker, marker.decode().encode("utf-16le")):
                with self.subTest(marker=marker, data=data), self.assertRaises(Fault) as error:
                    scan_stream(io.BytesIO(data))
                self.assertEqual(error.exception.code, "DELIVERY_DEBUG_CONTENT")

    def test_chunk_boundary_does_not_hide_or_invent_markers(self):
        for encoding in ("ascii", "utf-16le"):
            for suffix, rejected in (("Pad", False), ("", True)):
                marker = ("AppLoopPencil" + suffix).encode(encoding)
                for split in (1, len("AppLoopPencil".encode(encoding))):
                    data = b"!" * (1024 * 1024 - split) + marker + b"!"
                    with self.subTest(encoding=encoding, suffix=suffix, split=split):
                        if rejected:
                            with self.assertRaises(Fault):
                                scan_stream(io.BytesIO(data))
                        else:
                            self.assertEqual(scan_stream(io.BytesIO(data)), len(data))

    def test_nested_artifact_names_and_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nested = root / "Payload" / "AppLoopPencilPad.app" / "PlugIns" / "Widget.appex"
            nested.mkdir(parents=True)
            payload = nested / "Info.plist"
            payload.write_bytes(b"AppLoopPencilPad")
            scan_directory(root / "Payload")
            archive = root / "release.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
                out.writestr("Payload/AppLoopPencilPad.app/PlugIns/Widget.appex/Info.plist", payload.read_bytes())
            scan_zip(archive)
            payload.write_bytes(b"APPLOOP_PENCIL")
            with self.assertRaises(Fault):
                scan_directory(root / "Payload")
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
                out.writestr("Payload/AppLoopPencilPad.app/PlugIns/Widget.appex/libAppLoopPencil.dylib", b"clean")
            with self.assertRaises(Fault):
                scan_zip(archive)

    def test_swift_symbol_is_not_a_provider_credential(self):
        sample = b"_$sxIeAgHr_abcdefghijklmno0123456789"
        self.assertEqual(scan_stream(io.BytesIO(sample)), len(sample))

    def test_synthetic_provider_prefixes_and_inline_keys_still_fail(self):
        for prefix in (b"ghr_", b"ghp_", b"github_pat_", b"xoxb-", b"AKIA", b"ASIA", b"AIza"):
            with self.subTest(prefix=prefix), self.assertRaises(Fault) as error:
                scan_stream(io.BytesIO(b"payload=" + prefix + b"A" * 32))
            self.assertEqual(error.exception.code, "DELIVERY_SECRET_CONTENT")
        with self.assertRaises(Fault) as error:
            scan_stream(io.BytesIO(b"ClientSecret = 'synthetic-credential'"))
        self.assertEqual(error.exception.code, "DELIVERY_SECRET_CONTENT")

    def test_login_codes_are_private_but_failure_codes_are_readable(self):
        report = {"login": {"code": "demo-only", "authCode": "demo-only", "otp": "demo-only"},
                  "failure": {"code": "LOGIN_FAILED", "message": "Sign in again."},
                  "http": {"code": 503}}
        sanitized = redact(report)
        self.assertNotIn("demo-only", str(sanitized))
        self.assertEqual(sanitized["failure"], report["failure"])
        self.assertEqual(sanitized["http"], report["http"])

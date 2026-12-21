import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from apploop import inventory
from apploop.extension_api import Fault
from apploop.gallery import generate_sample_png


class InventoryTests(unittest.TestCase):
    def test_catalog_scope_partial_availability_and_privacy(self):
        uid = "A1A1A1A1-2222-1234-AAAA-BBBBBBBBBBBB"
        info = {"udid": uid, "isAvailable": True, "state": "Booted",
                "name": "Private Name", "deviceTypeIdentifier": "Apple.iPhone-19-Pro"}
        response = {"devices": {"com.apple.iOS-18-1": [info], "com.apple.watchOS-10": [info]}}
        with tempfile.TemporaryDirectory() as scratch, patch.object(inventory.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(response).encode())), \
                patch.object(inventory.android, "handle", side_effect=Fault("UNAVAILABLE", "No SDK")), \
                patch.object(inventory.physical, "handle", return_value={"devices": []}):
            result = inventory.handle("devices_list", {}, Path(scratch), Path(scratch))
        self.assertEqual(len(result["devices"]), 1)
        self.assertEqual(result["devices"][0]["version"], "18.1")
        self.assertFalse(result["sources"]["avd"]["available"])
        self.assertTrue(result["sources"]["physical"]["available"])
        self.assertNotIn("Private Name", json.dumps(result))
        self.assertNotIn(uid, json.dumps(result))

    def test_capture_opt_in_device_binding_and_removal(self):
        args = {"key": "a" * 32, "allowPreview": False}
        target = {"state": "booted", "uid": "owned", "key": args["key"]}
        wrote = []

        def screenshot(cmd, **kwargs):
            self.assertEqual(cmd[:5], ["xcrun", "simctl", "io", "owned", "screenshot"])
            path = Path(cmd[-1])
            self.assertEqual(path.parent, Path(kwargs["cwd"]))
            self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
            path.write_bytes(generate_sample_png())
            wrote.append(path)

        with patch.object(inventory, "_simulators", return_value=[target]), \
                patch.object(inventory.subprocess, "run", side_effect=screenshot):
            with self.assertRaises(Fault):
                inventory.handle("devices_preview", args, None, None)
            args["allowPreview"] = True
            with self.assertRaises(Fault):
                inventory.handle("devices_preview", {**args, "key": "b" * 32}, None, None)
            self.assertFalse(wrote)
            self.assertEqual(inventory.handle("devices_preview", args, None, None)["width"], 64)
        self.assertFalse(wrote[0].exists())

    def test_studio_cannot_sign_or_launch_jobs(self):
        for name in ("delivery_execute", "physical_install", "android_install", "runner_submit", "build"):
            self.assertNotIn(name, inventory.STUDIO_TOOLS)

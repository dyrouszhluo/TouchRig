"""Aggregate local targets without equating catalog entries with live sessions."""

import base64
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zlib

from .android_ui import _png_chunks

from . import android, physical
from .extension_api import Fault, tool

TOOLS = [
    tool("devices_preview", "Read one transient screen of a booted iOS Simulator, with explicit permission.",
         {"key": {"type": "string", "pattern": "^[a-f0-9]{32}$"}, "allowPreview": {"type": "boolean"}},
         ("key", "allowPreview")),
    tool("devices_list", "Discover local iOS simulators, paired iOS devices, Android devices and AVDs. "
         "A failed backend is reported separately, never as an empty passing device test.", {}),
]
# This is intentionally narrower than MCP. Never serve installer, builds, arbitrary
# providers, approvals, signing or runner administration from a web page.
STUDIO_TOOLS = frozenset({
    "devices_list", "devices_preview", "android_emulator_start", "android_emulator_stop",
    "android_start", "android_stop", "android_preview", "android_snapshot", "android_tap", "android_stream", "android_timeline",
    "physical_status", "physical_start", "physical_stop",
})


def _key(kind, identifier):
    return hashlib.sha256((kind + "\0" + identifier).encode("utf-8")).hexdigest()[:32]


def _simulators(*, with_ids=False):
    try:
        result = subprocess.run(["xcrun", "simctl", "list", "devices", "available", "-j"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True)
        devices = json.loads(result.stdout)["devices"]
        rows = []
        for runtime, values in devices.items():
            if ".iOS-" not in runtime:
                continue
            for value in values:
                uid = value["udid"]
                if not re.fullmatch(r"[A-Fa-f0-9-]{36}", uid) or not value.get("isAvailable"):
                    continue
                model = value.get("deviceTypeIdentifier", "").split(".")[-1].replace("-", " ")
                if not model.startswith(("iPad", "iPhone")) or not model.isascii():
                    model = "iOS Simulator"
                rows.append({**({"uid": uid} if with_ids else {}), "key": _key("simulator", uid), "model": "simulator",
                             "name": model[:60], "version": runtime.split(".iOS-")[-1].replace("-", "."),
                             "state": "booted" if value.get("state") == "Booted" else "offline"})
        return rows
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        raise Fault("SIMULATOR_UNAVAILABLE", "iOS Simulator discovery failed.", 3) from None


def _discover(source, project, home):
    if source == "simulator":
        return _simulators()
    if source == "physical":
        data = physical.handle("physical_devices", {}, project, home)
        return [{"key": _key(source, item["device"]), "model": source,
                 "name": item["productType"], "version": item["osVersion"],
                 "state": item["state"], "paired": item["paired"], "device": item["device"],
                 "developerMode": item["developerMode"]} for item in data["devices"]]
    if source == "avd":
        return [{"key": _key(source, name), "model": source, "name": name[:78], "avd": name,
                 "state": "template"} for name in android.handle("android_avds", {}, project, home)["avds"]]
    data = android.handle("android_devices", {}, project, home)
    return [{"key": _key(source, item.get("leaseId") or item["serial"]), "model": source,
             "name": "Android Emulator" if item["kind"] == "emulator" else "Android",
             **item} for item in data["devices"]]


def handle(name, args, project, home):
    if name == "devices_preview":
        if args.get("allowPreview") is not True:
            raise Fault("PREVIEW_FORBIDDEN", "Preview requires explicit permission.", 3)
        matches = [row for row in _simulators(with_ids=True)
                   if row["key"] == args.get("key") and row["state"] == "booted"]
        if len(matches) != 1:
            raise Fault("PREVIEW_UNAVAILABLE", "Select a single booted simulator.", 3)
        try:
            # Some simctl releases interpret "-" as a literal filename. Never
            # let a preview write to the user's current working directory.
            with tempfile.TemporaryDirectory(prefix="apploop-preview-") as scratch:
                image = Path(scratch) / "frame.png"
                subprocess.run(["xcrun", "simctl", "io", matches[0]["uid"], "screenshot", str(image)],
                               cwd=scratch, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, check=True)
                if image.is_symlink() or not image.is_file() or image.stat().st_size > 24 * 1024 * 1024:
                    raise ValueError
                width, height, png = _png_chunks(image.read_bytes())
        except (OSError, ValueError, zlib.error, subprocess.SubprocessError):
            raise Fault("PREVIEW_UNAVAILABLE", "Simulator preview failed.", 3) from None
        return {"width": width, "height": height, "mimeType": "image/png",
                "data": base64.b64encode(png).decode("ascii")}
    entries, availability = [], {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        tasks = {key: executor.submit(_discover, key, project, home)
                 for key in ("simulator", "physical", "android", "avd")}
        for key, task in tasks.items():
            try:
                rows = task.result()
                availability[key] = {"available": True, "count": len(rows)}
                entries.extend(rows)
            except Fault as exc:
                availability[key] = {"available": False, "code": exc.code}
            except Exception:
                availability[key] = {"available": False, "code": "DISCOVERY_FAILED"}
    return {"devices": entries, "sources": availability}

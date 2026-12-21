"""Release simulator startup, separate from Debug smoke and device signing."""
import hashlib
import json
import os
import pwd
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import time

from .app_exit import Launch, alive
from .delivery_build import scan_directory
from .device import Device
from .provenance import tree_digest
from .xcui import XCUISession


def _build(source, settings, bundle, work):
    relative = Path(settings["project"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Expected a relative Xcode project")
    project = (source / relative).resolve(strict=True)
    scheme = settings["scheme"]
    if (not project.is_relative_to(source) or project.suffix not in (".xcodeproj", ".xcworkspace")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,100}", scheme)):
        raise ValueError("Invalid project or scheme")
    derived = work / "Derived"
    subprocess.run(["/usr/bin/xcodebuild", "-quiet",
                    "-workspace" if project.suffix == ".xcworkspace" else "-project", str(project), "-scheme", scheme,
                    "-configuration", "Release", "-sdk", "iphonesimulator", "-destination",
                    "generic/platform=iOS Simulator", "-derivedDataPath", str(derived),
                    "CODE_SIGNING_ALLOWED=NO", "DEBUG_INFORMATION_FORMAT=dwarf-with-dsym"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   cwd=source, timeout=480, check=True)
    products = derived / "Build/Products/Release-iphonesimulator"
    app, = products.glob("*.app")
    if app.resolve() != app:
        raise ValueError("Indirect product")
    scan_directory(app)
    info = plistlib.loads((app / "Info.plist").read_bytes())
    if info["CFBundleIdentifier"] != bundle or info["DTPlatformName"] != "iphonesimulator":
        raise ValueError("Unexpected product")
    return app, info


def _observe(sim, app, bundle, target, work):
    sim.install(app, bundle)
    started = time.time()
    pid = sim.launch(bundle, {}, [])
    launch = Launch(app, bundle, sim.udid, started, pid)
    # The verifier isolates HOME. CrashReporter uses the actual account directory.
    diagnostics = Path(pwd.getpwuid(os.geteuid()).pw_dir) / "Library/Logs/DiagnosticReports"
    try:
        for _ in range(15):
            if not alive(pid):
                return launch.diagnose(directory=diagnostics)["code"]
            time.sleep(.2)
        with XCUISession(sim.udid, bundle, work / "ui", launch.guard(None)) as ui:
            for _ in range(25):
                snapshot = ui.request("snapshot")
                if snapshot.get("ok") and target in snapshot["visible"]:
                    break
                time.sleep(.2)
            else:
                return "UI_ASSERTION"
    except Exception:
        if alive(pid):
            return "VERIFICATION_FAILED"
    return None if alive(pid) else launch.diagnose(directory=diagnostics)["code"]


def verify(source, request):
    source = source.resolve(strict=True)
    review, settings = request["review"], request["settings"]
    if (request["kind"] != "release" or request["check"] != "startup"
            or review["platform"] != "ios" or review["buildConfiguration"] != {
                "configuration": "Release", "xcodeProject": settings["project"], "scheme": settings["scheme"]}
            or set(settings) != {"project", "scheme", "visible"}
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", settings["visible"])):
        raise ValueError("Unsupported release probe")
    bundle = review["bundleId"]
    with tempfile.TemporaryDirectory(prefix="touchrig-release-") as tmp:
        work = Path(tmp).resolve()
        app, info = _build(source, settings, bundle, work)
        digest = tree_digest(app, source=False, cancelled=lambda: False)
        if not digest:
            raise ValueError("Unmeasured product")
        with Device(work / "lease") as sim:
            environment = [sim.runtime_id, sim.runtime_build, sim.device_type_id,
                           info["DTSDKBuild"], info["DTXcodeBuild"]]
            if not all(environment):
                raise ValueError("Unknown simulator")
            failure = _observe(sim, app, bundle, settings["visible"], work)
        if sim.cleanup != "complete":
            failure = "CLEANUP_FAILED"
        return {"requestId": request["requestId"], "outcome": "failed" if failure else "passed",
                "exitCode": int(bool(failure)), "cleanup": sim.cleanup, "configuration": "Release-iphonesimulator",
                "debugBridge": False, "layer": "simulator", "fresh": True, "replayed": False, "appDigest": digest,
                "environmentDigest": hashlib.sha256(json.dumps(environment).encode()).hexdigest(),
                "checks": [{"name": "startup", "passed": not failure}],
                "failure": {"code": failure} if failure else None}

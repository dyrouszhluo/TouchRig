"""G01 + G02 video isolation. Only touches disposable simulators created here."""
import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
APP = "dev.apploop.captureprobe"


def run(*cmd, **kwargs):
    return subprocess.run(cmd, check=True, **kwargs)


def sim(*args, **kwargs):
    return run("xcrun", "simctl", *args, stdout=subprocess.PIPE, text=True, **kwargs).stdout.strip()


@contextlib.contextmanager
def device(app):
    udid = sim("create", "AppLoop-G-" + uuid.uuid4().hex[:8],
               "com.apple.CoreSimulator.SimDeviceType.iPhone-17",
               "com.apple.CoreSimulator.SimRuntime.iOS-27-3")
    try:
        sim("bootstatus", udid, "-b", timeout=180)
        sim("install", udid, app)
        docs = Path(sim("get_app_container", udid, APP, "data")) / "Documents"
        docs.mkdir(exist_ok=True)
        yield udid, docs
    finally:
        try:
            sim("shutdown", udid)
        finally:
            sim("delete", udid)


def tape(tmp, values, docs):
    with (tmp / "input").open("wb") as out:
        run(tmp / "generate", *values, stdout=out)
    data = (tmp / "input").read_bytes()
    stride = 640 * 480 * 4
    assert len(data) == stride * len(values)
    with (docs / "frames").open("wb") as f:
        for offset in range(0, len(data), stride):
            frame = data[offset:offset+stride]
            (tmp / "one").write_bytes(frame)
            (tmp / "out").unlink(missing_ok=True)
            run(tmp / "frame-cli", "transport-file", "--input", tmp / "one", "--output", tmp / "out", stdout=subprocess.DEVNULL)
            transferred = (tmp / "out").read_bytes()
            assert frame == transferred
            f.write(transferred)


def launch(tmp, dev):
    udid, docs = dev
    for name in ("receipt", "decoded.txt"):
        (docs / name).unlink(missing_ok=True)
    sim("launch", udid, APP, env=dict(os.environ, SIMCTL_CHILD_AL_EXTERNAL="1",
        SIMCTL_CHILD_DYLD_INSERT_LIBRARIES=str(tmp / "Bridge.dylib")))


def wait_for(path, n=1):
    for _ in range(200):
        if path.exists() and len(path.read_text().splitlines()) >= n:
            return path.read_text().splitlines()
        time.sleep(.1)
    raise RuntimeError(f"timeout {path}: {path.read_text() if path.exists() else 'missing'}")


def verify(dev, values):
    _, docs = dev
    assert wait_for(docs / "receipt") == [str(len(values))]
    expected = [s for s in values if s != "-"]
    actual = wait_for(docs / "decoded.txt", len(expected))
    assert actual == expected, (expected, actual)


def main(tmp, dual):
    app = tmp / "CaptureProbe.app"
    run("bash", ROOT / "labs/capture/build.sh", app)
    run("swiftc", HERE / "Generate.swift", "-o", tmp / "generate")
    run("xcrun", "--sdk", "iphonesimulator", "clang", "-target", "arm64-apple-ios17.0-simulator",
        "-dynamiclib", "-fobjc-arc", "-framework", "UIKit", "-framework", "Foundation",
        HERE / "Bridge.m", "-o", tmp / "Bridge.dylib")
    run("codesign", "-s", "-", "-f", tmp / "Bridge.dylib")
    run("swift", "build", "--package-path", ROOT / "labs/frames", "--scratch-path", tmp / "build")
    (tmp / "frame-cli").symlink_to(tmp / "build/debug/frame-cli")
    with device(app) as a:
        values = [s for _ in range(10) for s in (uuid.uuid4().hex, "-")]
        tape(tmp, values, a[1])
        launch(tmp, a)
        verify(a, values)
        print("G01: 10 random codes and 10 blanks passed", flush=True)
        sim("terminate", a[0], APP)
        if not dual:
            return
        with device(app) as b:
            other = ["B" + uuid.uuid4().hex for _ in range(24)]
            tape(tmp, other, b[1])
            launch(tmp, a)
            launch(tmp, b)
            seen = wait_for(a[1] / "decoded.txt")
            assert seen == values[::2][:len(seen)]
            wait_for(b[1] / "decoded.txt")
            assert not (a[1] / "receipt").exists(), "first stream already ended"
            sim("terminate", a[0], APP)
            verify(b, other)
            sim("terminate", b[0], APP)
            print("G02 video: survivor isolated; both stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dual", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("assertions must be enabled")
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory), args.dual)

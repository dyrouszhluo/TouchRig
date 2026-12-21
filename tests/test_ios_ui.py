import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_SH = ROOT / "providers" / "ios-ui" / "build.sh"
BRIDGE_SRC = ROOT / "providers" / "ios-ui" / "AppLoopUIBridge.m"


def _send_ui_command(documents_dir: Path, action: str, target: str = None, timeout: float = 2.0) -> dict:
    req_id = uuid.uuid4().hex
    payload = {"id": req_id, "action": action}
    if target is not None:
        payload["target"] = target

    in_path = documents_dir / "apploop-ui.in"
    out_path = documents_dir / "apploop-ui.out"
    tmp_path = documents_dir / f".apploop-ui.in.{req_id}.tmp"

    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, in_path)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if out_path.exists():
            try:
                resp = json.loads(out_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                time.sleep(0.01)
                continue
            if resp.get("id") == req_id:
                return resp
        time.sleep(0.01)
    raise TimeoutError(f"timeout waiting for {req_id}")


class TestIOSUIBridge(unittest.TestCase):
    def test_build_sh_produces_arm64_simulator_dylib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "libAppLoopUIBridge.dylib"
            proc = subprocess.run(
                [str(BUILD_SH), str(out_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(out_path.is_file())
            self.assertGreater(out_path.stat().st_size, 0)

            file_out = subprocess.check_output(["file", str(out_path)], text=True)
            self.assertIn("Mach-O 64-bit dynamically linked shared library arm64", file_out)

            otool_out = subprocess.check_output(["otool", "-l", str(out_path)], text=True)
            self.assertTrue("IOSSIMULATOR" in otool_out or "platform 7" in otool_out)

            deps_out = subprocess.check_output(["otool", "-L", str(out_path)], text=True)
            self.assertIn("UIKit.framework/UIKit", deps_out)
            self.assertIn("Foundation.framework/Foundation", deps_out)

    def test_build_sh_rejects_invalid_args(self) -> None:
        no_args = subprocess.run([str(BUILD_SH)], capture_output=True, text=True, check=False)
        self.assertNotEqual(no_args.returncode, 0)

        rel_arg = subprocess.run(
            [str(BUILD_SH), "relative/out.dylib"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(rel_arg.returncode, 0)

    def test_source_uses_public_apis_only(self) -> None:
        src = BRIDGE_SRC.read_text(encoding="utf-8")
        for forbidden in ("GSEvent", "IOHID", "dlopen", "system(", "popen("):
            self.assertNotIn(forbidden, src)
        for required in (
            "apploop-ui.in",
            "apploop-ui.out",
            "accessibilityElements",
            "accessibilityActivate",
            "UIControlEventTouchUpInside",
        ):
            self.assertIn(required, src)

    def test_protocol_roundtrip_with_fake_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            stop = threading.Event()
            state = {"visible": ["scanButton"]}

            def fake_bridge() -> None:
                last_id = None
                in_path = docs / "apploop-ui.in"
                out_path = docs / "apploop-ui.out"
                while not stop.is_set():
                    if in_path.exists():
                        req = json.loads(in_path.read_text(encoding="utf-8"))
                        rid = req.get("id")
                        if rid and rid != last_id:
                            last_id = rid
                            action = req.get("action")
                            target = req.get("target")
                            if action == "snapshot":
                                resp = {"id": rid, "ok": True, "visible": list(state["visible"]), "error": None}
                            elif action == "tap" and target in state["visible"]:
                                state["visible"] = ["loadingIndicator"]
                                resp = {"id": rid, "ok": True, "visible": list(state["visible"]), "error": None}
                            else:
                                resp = {
                                    "id": rid,
                                    "ok": False,
                                    "visible": list(state["visible"]),
                                    "error": f"target not found: {target}",
                                }
                            tmp_out = docs / f".apploop-ui.out.{rid}.tmp"
                            tmp_out.write_text(json.dumps(resp), encoding="utf-8")
                            os.replace(tmp_out, out_path)
                    time.sleep(0.01)

            t = threading.Thread(target=fake_bridge, daemon=True)
            t.start()
            try:
                snap = _send_ui_command(docs, "snapshot")
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["visible"], ["scanButton"])
                self.assertIsNone(snap["error"])

                tap_ok = _send_ui_command(docs, "tap", target="scanButton")
                self.assertTrue(tap_ok["ok"])
                self.assertEqual(tap_ok["visible"], ["loadingIndicator"])

                tap_miss = _send_ui_command(docs, "tap", target="retryButton")
                self.assertFalse(tap_miss["ok"])
                self.assertIn("retryButton", tap_miss["error"])
            finally:
                stop.set()
                t.join(timeout=1.0)


if __name__ == "__main__":
    unittest.main()

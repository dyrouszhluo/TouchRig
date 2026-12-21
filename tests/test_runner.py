"""Unit tests for apploop.runner using mocks and temporary directories (no simulator)."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import apploop
from apploop import runner
from apploop.build import failure_exit_code

@contextmanager
def _fake_peers(modules):
    # Relative imports consult package attributes before the module cache.
    peers = {name.rsplit(".", 1)[1]: module for name, module in modules.items()}
    with mock.patch.dict(sys.modules, modules), mock.patch.multiple(apploop, create=True, **peers):
        yield



class _FakeLoginServer:
    """In-process fake implementing the apploop.login.LoginServer contract (sandbox-safe)."""

    _registry: Dict[str, "_FakeLoginServer"] = {}

    def __init__(self, status: int, expected: str) -> None:
        self._status = int(status)
        self._expected = expected
        self.count = 0
        self._all_matched = True
        self.events: List[Dict[str, Any]] = []
        self.url = f"http://127.0.0.1:43210/r-{id(self)}/login"

    @property
    def matched(self) -> bool:
        return self.count > 0 and self._all_matched

    def handle_post(self, raw_body: bytes) -> int:
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except Exception:
            data = {}
        code = data.get("code") if isinstance(data, dict) else None
        self.count += 1
        ok = code == self._expected
        if not ok:
            self._all_matched = False
        self.events.append({"method": "POST", "path": "/login", "status": self._status, "matched": ok})
        return self._status

    def __enter__(self) -> "_FakeLoginServer":
        _FakeLoginServer._registry[self.url] = self
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _FakeLoginServer._registry.pop(self.url, None)


class _FakeHTTPResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def read(self) -> bytes:
        return b'{"ok":true}'

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _fake_urlopen(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
    import urllib.error

    srv = _FakeLoginServer._registry.get(req.full_url)
    if srv is None:
        raise urllib.error.URLError("no fake login server registered")
    status = srv.handle_post(req.data or b"")
    if status >= 400:
        raise urllib.error.HTTPError(req.full_url, status, "err", {}, None)
    return _FakeHTTPResponse(status)


class _FakeReportsModule:
    @staticmethod
    def redact(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace("synthetic-secret-token", "<redacted>").replace(runner.OFFLINE_SYNTHETIC_CODE, "<redacted>")
        if isinstance(value, list):
            return [_FakeReportsModule.redact(v) for v in value]
        if isinstance(value, dict):
            return {k: ("<redacted>" if k in ("token", "code") else _FakeReportsModule.redact(v)) for k, v in value.items()}
        return value

    @staticmethod
    def write_events(path: Path, events: List[Dict[str, Any]]) -> None:
        Path(path).write_text(json.dumps(events), encoding="utf-8")


class _FakeAppRuntime:
    """Background simulator of UI bridge + camera plugin + app HTTP POST."""

    def __init__(
        self,
        docs_dir: Path,
        login_url: str,
        camera_mode: str = "qr",
        buggy: bool = False,
        stale_ui_first: bool = True,
    ) -> None:
        self.docs_dir = docs_dir
        self.login_url = login_url
        self.camera_mode = camera_mode
        self.buggy = buggy
        self.stale_ui_first = stale_ui_first
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.visible = ["scanButton"]
        self.tapped: List[str] = []
        self.camera_delivered = 0
        self.last_req_id = ""
        self.seen_code: Optional[str] = None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _write_json(self, name: str, data: Dict[str, Any]) -> None:
        runner._atomic_write_json(self.docs_dir / name, data)

    def _loop(self) -> None:
        if self.stale_ui_first:
            self._write_json("apploop-ui.out", {"id": "stale-old-id", "ok": True, "visible": ["wrong"], "error": None})
        camera_ready = False
        while not self._stop.is_set():
            ui_in = self.docs_dir / "apploop-ui.in"
            if ui_in.exists():
                try:
                    req = json.loads(ui_in.read_text(encoding="utf-8"))
                except Exception:
                    req = None
                if isinstance(req, dict) and req.get("id") and req.get("id") != self.last_req_id:
                    self.last_req_id = str(req["id"])
                    if req.get("action") == "tap":
                        target = str(req.get("target"))
                        self.tapped.append(target)
                        if target == "scanButton":
                            self.visible = ["scanningIndicator"]
                            camera_ready = True
                            self._write_json("apploop-camera.json", {"ready": True, "delivered": 0, "error": None})
                    self._write_json("apploop-ui.out", {"id": self.last_req_id, "ok": True, "visible": list(self.visible), "error": None})

            if camera_ready and self.camera_delivered == 0 and (self.docs_dir / "apploop-camera.play").exists():
                bgra_bytes = (self.docs_dir / "apploop-camera.bgra").read_bytes()
                self.camera_delivered = 1
                self._write_json("apploop-camera.json", {"ready": True, "delivered": 1, "error": None})
                if self.camera_mode == "qr":
                    code = bgra_bytes.decode("utf-8", errors="ignore").strip()
                    self.seen_code = code
                    self.visible = ["loadingIndicator"]
                    body = json.dumps({"code": code}).encode("utf-8")
                    srv = _FakeLoginServer._registry[self.login_url]
                    status = srv.handle_post(body)
                    if status == 200:
                        self.visible = ["loggedIn"]
                    elif self.buggy:
                        self.visible = ["loadingIndicator"]
                    else:
                        self.visible = ["retryButton"]
                else:
                    self.visible = ["scanningIndicator"]
            time.sleep(0.01)


def _make_fake_runtime_root(base: Path, omit_provider: Optional[str] = None, empty_plugin: Optional[str] = None) -> Path:
    root = base / "runtime"
    (root / "examples" / "scan-login" / "ScanLogin.xcodeproj").mkdir(parents=True, exist_ok=True)
    for name, rel_parts, _ in runner.PROVIDER_SPECS:
        if name == omit_provider:
            continue
        script = root.joinpath(*rel_parts)
        script.parent.mkdir(parents=True, exist_ok=True)
        if name == empty_plugin:
            content = "#!/usr/bin/env bash\nexit 0\n"
        elif name == "media":
            content = (
                "#!/usr/bin/env bash\n"
                "set -e\n"
                'cat <<\'EOF\' > "$1"\n'
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                "code = args[args.index('--code') + 1]\n"
                "out = args[args.index('--output') + 1]\n"
                "open(out, 'wb').write(b'BLANK' if code == '-' else code.encode('utf-8'))\n"
                "EOF\n"
                'chmod +x "$1"\n'
            )
        else:
            content = '#!/usr/bin/env bash\nset -e\necho "fake-dylib" > "$1"\n'
        script.write_text(content, encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return root


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "MyApp.xcodeproj").mkdir()
        self.work = self.base / "work"
        self.work.mkdir()
        self.runtime_root = _make_fake_runtime_root(self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patch_fast_timeouts(self) -> List[Any]:
        return [
            mock.patch.object(runner, "RUNTIME_ROOT", self.runtime_root),
            mock.patch.object(runner, "DEFAULT_POLL_INTERVAL", 0.01),
            mock.patch.object(runner, "DEFAULT_UI_TIMEOUT", 1.5),
            mock.patch.object(runner, "DEFAULT_CAMERA_READY_TIMEOUT", 1.5),
            mock.patch.object(runner, "DEFAULT_CAMERA_DELIVERY_TIMEOUT", 1.5),
            mock.patch.object(runner, "DEFAULT_NETWORK_TIMEOUT", 1.5),
            mock.patch.object(runner, "DEFAULT_NEGATIVE_WAIT", 0.15),
            mock.patch.object(runner, "DEFAULT_EXPECT_TIMEOUT", 0.4),
        ]

    def _install_fake_peer_modules(
        self,
        scenario_def: Optional[Dict[str, Any]] = None,
        scenarios_list: Optional[List[Dict[str, Any]]] = None,
        camera_mode: str = "qr",
        buggy: bool = False,
        device_cleanup: str = "complete",
        build_ok: bool = True,
        records: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        rec = records if records is not None else {}

        scenarios_mod = types.ModuleType("apploop.scenarios")
        scenarios_mod.list_scenarios = lambda proj: list(scenarios_list or [{"name": "scan-login", "source": "builtin"}])
        scenarios_mod.load = lambda proj, name: dict(scenario_def or {})

        build_mod = types.ModuleType("apploop.build")

        def fake_build(proj: Path, rel_path: str, scheme: str, derived: Path, variant: str, cancelled: Any) -> Dict[str, Any]:
            rec["build_args"] = {"project": proj, "path": rel_path, "scheme": scheme, "derived": derived, "variant": variant}
            if not build_ok:
                return {"ok": False, "app": None, "bundleId": None, "diagnostics": [{"file": "A.swift", "line": 1, "message": "err"}], "exitCode": 4}
            app_dir = derived / "ScanLogin.app"
            app_dir.mkdir(parents=True, exist_ok=True)
            return {"ok": True, "app": str(app_dir), "bundleId": "dev.apploop.scanlogin", "diagnostics": [], "exitCode": 0}

        build_mod.build = fake_build
        build_mod.failure_exit_code = failure_exit_code

        device_mod = types.ModuleType("apploop.device")

        class FakeDevice:
            def __init__(self, work: Path, cancelled: Any) -> None:
                self.work = work
                self.cancelled = cancelled
                self.udid = "FAKE-SIM-UDID"
                self.cleanup = device_cleanup
                self._docs = work / "sim-docs"
                self._docs.mkdir(parents=True, exist_ok=True)
                self._runtime: Optional[_FakeAppRuntime] = None
                rec["device"] = self
                rec["terminated"] = False
                rec["screenshots"] = []

            def __enter__(self) -> "FakeDevice":
                return self

            def install(self, app: Path, bundle: str) -> Path:
                rec["installed"] = (app, bundle)
                return self._docs

            def launch(self, bundle: str, env: Dict[str, str], dylibs: List[Path]) -> int:
                rec["launch_env"] = dict(env)
                rec["launch_dylibs"] = list(dylibs)
                self._runtime = _FakeAppRuntime(self._docs, env["APPLOOP_LOGIN_URL"], camera_mode=camera_mode, buggy=buggy)
                self._runtime.start()
                rec["app_runtime"] = self._runtime
                return os.getpid()

            def screenshot(self, output: Path) -> None:
                Path(output).write_bytes(b"\x89PNG\r\n\x1a\nfake")
                rec["screenshots"].append(Path(output))

            def terminate(self, bundle: str) -> None:
                rec["terminated"] = True
                if self._runtime is not None:
                    self._runtime.stop()

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                if self._runtime is not None:
                    self._runtime.stop()
                rec["device_exited"] = True

        device_mod.Device = FakeDevice

        login_mod = types.ModuleType("apploop.login")
        login_mod.LoginServer = _FakeLoginServer

        reports_mod = types.ModuleType("apploop.reports")
        reports_mod.redact = _FakeReportsModule.redact
        reports_mod.write_events = _FakeReportsModule.write_events

        smoke_mod = types.ModuleType("apploop.smoke")
        smoke_mod.list_scenarios = lambda proj: []
        smoke_mod.match = lambda proj, name: False
        smoke_mod.execute = lambda proj, scen, var, w, canc, prog: {"scenario": scen, "outcome": "passed", "exitCode": 0, "cleanup": "complete", "failure": None, "assertions": [], "inputs": {}, "unverified": []}

        return {
            "apploop.scenarios": scenarios_mod,
            "apploop.build": build_mod,
            "apploop.device": device_mod,
            "apploop.login": login_mod,
            "apploop.reports": reports_mod,
            "apploop.smoke": smoke_mod,
        }

    def test_default_timing_constants_match_contract(self) -> None:
        self.assertEqual(runner.DEFAULT_NETWORK_TIMEOUT, 8.0)
        self.assertEqual(runner.DEFAULT_NEGATIVE_WAIT, 2.0)

    def test_doctor_json_safe_and_missing_capabilities(self) -> None:
        checks = [{"name": "xcode", "ok": True}]
        with mock.patch.object(runner, "RUNTIME_ROOT", self.runtime_root), \
                mock.patch("shutil.which", return_value="/usr/bin/fake"), \
                mock.patch.object(runner, "_xcode_checks", return_value=checks):
            res = runner.doctor(self.project)
        self.assertTrue(res["ok"])
        self.assertEqual(res["exitCode"], 0)
        dumped = json.dumps(res)
        self.assertNotIn(str(self.base), dumped)

        missing_root = _make_fake_runtime_root(self.base / "m", omit_provider="ios-camera")
        with mock.patch.object(runner, "RUNTIME_ROOT", missing_root), \
                mock.patch("shutil.which", return_value="/usr/bin/fake"), \
                mock.patch.object(runner, "_xcode_checks", return_value=checks):
            res2 = runner.doctor(self.base / "nonexistent")
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["exitCode"], 3)
        self.assertIn("providers/ios-camera/build.sh", res2["missing"])
        self.assertIn("project", res2["missing"])

    def test_list_scenarios_includes_offline_check(self) -> None:
        mods = self._install_fake_peer_modules(scenarios_list=[{"name": "scan-login", "path": "/Users/secret/a.json"}])
        with _fake_peers(mods):
            items = runner.list_scenarios(self.project)
        names = [i["name"] for i in items]
        self.assertIn("scan-login", names)
        self.assertIn("offline-check", names)
        self.assertNotIn("/Users/secret", json.dumps(items))

    def test_offline_check_passes_without_device(self) -> None:
        mods = self._install_fake_peer_modules()
        mods.pop("apploop.device")  # ensure Device is never needed
        mods.pop("apploop.reports")  # exercise the actual timeline export and redactor
        progress: List[str] = []
        with _fake_peers(mods), mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            rep = runner.execute(self.project, "offline-check", "fixed", self.work, lambda: False, progress.append)
        self.assertEqual(rep["outcome"], "passed")
        self.assertEqual(rep["exitCode"], 0)
        self.assertEqual(rep["cleanup"], "complete")
        self.assertIsNone(rep["failure"])
        self.assertIn("simulator", rep["unverified"])
        raw = (self.work / "artifacts" / "timeline.json").read_text(encoding="utf-8")
        timeline = json.loads(raw)
        self.assertEqual(set(timeline), {"events"})
        self.assertEqual([event["event"] for event in timeline["events"]],
                         ["offline_check_start", "offline_login_done", "offline_redaction_done"])
        self.assertEqual(timeline["events"][1]["status"], 200)
        self.assertEqual(timeline["events"][1]["count"], 1)
        self.assertTrue(timeline["events"][1]["matched"])
        dumped = json.dumps(rep) + raw
        self.assertNotIn(runner.OFFLINE_SYNTHETIC_CODE, dumped)
        self.assertNotIn("synthetic-secret-token", dumped)

    def test_offline_probe_detects_each_individual_redaction_failure(self) -> None:
        from apploop import reports
        redact = reports.redact
        for name in ("code", "token", "path"):
            with self.subTest(name=name):
                def broken(value):
                    safe = redact(value)
                    if isinstance(value, dict) and set(value) == {"code", "token", "path"}:
                        safe[name] = value[name]
                    return safe

                with mock.patch.object(reports, "redact", side_effect=broken):
                    result = runner.execute(self.project, "offline-check", "fixed",
                                            self.work / name, lambda: False, None)
                self.assertEqual(result["outcome"], "failed")
                self.assertEqual(result["exitCode"], 1)
                self.assertEqual(result["failure"]["step"], 2)
                self.assertEqual([a["name"] for a in result["assertions"] if not a["passed"]],
                                 ["offline_reports_redact"])
                for private in (runner.OFFLINE_SYNTHETIC_CODE, "synthetic-secret-token", "/Users/example"):
                    self.assertNotIn(private, json.dumps(result))

    def test_scan_login_sample_pass_and_artifacts(self) -> None:
        scene = {
            "version": 1,
            "name": "scan-login",
            "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr",
            "network": {"status": 500},
            "steps": [
                {"tap": "scanButton"},
                {"play": "camera"},
                {"expect": {"requests": 1}},
                {"expect": {"visible": "retryButton"}},
                {"expect": {"absent": "loadingIndicator"}},
            ],
        }
        rec: Dict[str, Any] = {}
        mods = self._install_fake_peer_modules(scenario_def=scene, camera_mode="qr", buggy=False, records=rec)
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods):
                rep = runner.execute(self.project, "scan-login", "fixed", self.work, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(rep["outcome"], "passed")
        self.assertEqual(rep["exitCode"], 0)
        self.assertEqual(rep["cleanup"], "complete")
        self.assertEqual(rep["inputs"]["deliveryLayer"], "avcapture-video-data-output")
        self.assertEqual(rep["inputs"]["deliveredCount"], 1)
        self.assertEqual(len(rep["inputs"]["configHash"]), 64)
        self.assertEqual(rep["inputs"]["source"], "sample:scan-login")
        self.assertTrue(len(rep["unverified"]) > 0)
        self.assertFalse((self.work / "derived").exists())
        self.assertFalse((self.work / "providers").exists())
        self.assertFalse((self.work / "tmp").exists())
        self.assertTrue(rec["terminated"])
        self.assertTrue(rec["device_exited"])
        self.assertEqual(rec["build_args"]["derived"], self.work / "derived")
        self.assertEqual(rec["launch_env"]["APPLOOP_CAMERA"], "1")
        self.assertEqual(rec["launch_env"]["APPLOOP_UI"], "1")
        self.assertEqual(rec["launch_env"]["APPLOOP_TARGET_BUNDLE"], "dev.apploop.scanlogin")
        self.assertEqual(len(rec["launch_dylibs"]), 2)

        artifacts = sorted(p.name for p in (self.work / "artifacts").iterdir())
        self.assertEqual(artifacts, ["screenshot.png", "timeline.json", "ui-snapshot.json"])
        for p in (self.work / "artifacts").iterdir():
            self.assertTrue(p.is_file())

        seen_code = rec["app_runtime"].seen_code
        self.assertIsNotNone(seen_code)
        combined = (
            json.dumps(rep)
            + (self.work / "artifacts" / "timeline.json").read_text(encoding="utf-8")
            + (self.work / "artifacts" / "ui-snapshot.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(seen_code, combined)
        self.assertNotIn(str(self.base), combined)

    def test_scan_login_buggy_fails_and_captures_screenshot(self) -> None:
        scene = {
            "version": 1,
            "name": "scan-login",
            "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr",
            "network": {"status": 500},
            "steps": [
                {"tap": "scanButton"},
                {"play": "camera"},
                {"expect": {"requests": 1}},
                {"expect": {"visible": "retryButton"}},
                {"expect": {"absent": "loadingIndicator"}},
            ],
        }
        mods = self._install_fake_peer_modules(scenario_def=scene, camera_mode="qr", buggy=True)
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods):
                rep = runner.execute(self.project, "scan-login", "buggy", self.work, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(rep["outcome"], "failed")
        self.assertEqual(rep["exitCode"], 1)
        self.assertEqual(rep["failure"]["code"], "ASSERTION_FAILED")
        self.assertTrue((self.work / "artifacts" / "screenshot.png").is_file())

    def test_user_project_privacy_screenshot_policy(self) -> None:
        scene = {
            "version": 1,
            "name": "user-scan",
            "app": {"path": "MyApp.xcodeproj", "scheme": "MyApp"},
            "camera": "qr",
            "network": {"status": 200},
            "steps": [
                {"tap": "scanButton"},
                {"play": "camera"},
                {"expect": {"requests": 1}},
                {"expect": {"visible": "loggedIn"}},
            ],
        }
        mods = self._install_fake_peer_modules(scenario_def=scene, camera_mode="qr")
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods):
                rep_pass = runner.execute(self.project, "user-scan", "fixed", self.work, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(rep_pass["outcome"], "passed")
        self.assertFalse((self.work / "artifacts" / "screenshot.png").exists())
        self.assertTrue((self.work / "artifacts" / "ui-snapshot.json").is_file())

        # Now force failure on user project -> screenshot MUST STILL NOT be captured for privacy.
        work_fail = self.base / "work-fail"
        scene_fail = dict(scene, steps=[{"tap": "scanButton"}, {"play": "camera"}, {"expect": {"requests": 1}}, {"expect": {"visible": "neverAppears"}}])
        mods_fail = self._install_fake_peer_modules(scenario_def=scene_fail, camera_mode="qr")
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods_fail):
                rep_fail = runner.execute(self.project, "user-scan", "fixed", work_fail, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(rep_fail["outcome"], "failed")
        self.assertFalse((work_fail / "artifacts" / "screenshot.png").exists())
        self.assertTrue(rep_pass["inputs"]["source"].startswith(("project:", "git:")))
        self.assertNotIn(str(self.project), rep_pass["inputs"]["source"])

    def test_scan_blank_waits_negative_window_and_zero_requests(self) -> None:
        scene = {
            "version": 1,
            "name": "scan-blank",
            "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "blank",
            "network": {"status": 200},
            "steps": [
                {"tap": "scanButton"},
                {"play": "camera"},
                {"expect": {"requests": 0}},
                {"expect": {"visible": "scanningIndicator"}},
            ],
        }
        mods = self._install_fake_peer_modules(scenario_def=scene, camera_mode="blank")
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            t0 = time.monotonic()
            with _fake_peers(mods):
                rep = runner.execute(self.project, "scan-blank", "fixed", self.work, lambda: False, lambda _: None)
            elapsed = time.monotonic() - t0
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(rep["outcome"], "passed")
        self.assertEqual(rep["exitCode"], 0)
        self.assertGreaterEqual(elapsed, 0.14)

    def test_missing_provider_and_missing_plugin_codes(self) -> None:
        scene = {
            "version": 1, "name": "scan-login", "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr", "network": {"status": 500}, "steps": [{"tap": "scanButton"}],
        }
        mods = self._install_fake_peer_modules(scenario_def=scene)

        missing_root = _make_fake_runtime_root(self.base / "mp", omit_provider="ios-ui")
        with mock.patch.object(runner, "RUNTIME_ROOT", missing_root), _fake_peers(mods):
            rep1 = runner.execute(self.project, "scan-login", "fixed", self.work, lambda: False, lambda _: None)
        self.assertEqual(rep1["exitCode"], 3)
        self.assertEqual(rep1["failure"]["code"], "MISSING_PROVIDER")

        empty_root = _make_fake_runtime_root(self.base / "ep", empty_plugin="ios-camera")
        with mock.patch.object(runner, "RUNTIME_ROOT", empty_root), _fake_peers(mods):
            rep2 = runner.execute(self.project, "scan-login", "fixed", self.base / "w2", lambda: False, lambda _: None)
        self.assertEqual(rep2["exitCode"], 3)
        self.assertEqual(rep2["failure"]["code"], "MISSING_PLUGIN")

    def test_public_failure_category_does_not_expose_a_private_code(self) -> None:
        from apploop import reports
        events = []
        runner._record_event(events, "error", step=4, failureCode="APP_CRASHED", code="OTPPRIVATE")
        runner._write_timeline(self.work, events, reports)
        raw = (self.work / "timeline.json").read_text()
        self.assertNotIn("OTPPRIVATE", raw)
        event = json.loads(raw)["events"][-1]
        self.assertEqual(event["failureCode"], "APP_CRASHED")
        self.assertEqual(event["code"], "[REDACTED]")

    def test_cancellation_and_cleanup_failure(self) -> None:
        scene = {
            "version": 1, "name": "scan-login", "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr", "network": {"status": 500}, "steps": [{"tap": "scanButton"}, {"play": "camera"}, {"expect": {"requests": 1}}],
        }
        # Cancellation mid-run
        cancel_flag = {"now": False}

        def progress_cb(stage: str) -> None:
            if stage == "run_steps":
                cancel_flag["now"] = True

        rec: Dict[str, Any] = {}
        mods = self._install_fake_peer_modules(scenario_def=scene, records=rec)
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods):
                rep_cancel = runner.execute(self.project, "scan-login", "fixed", self.work, lambda: cancel_flag["now"], progress_cb)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep_cancel["outcome"], "cancelled")
        self.assertEqual(rep_cancel["exitCode"], 5)
        self.assertEqual(rep_cancel["failure"]["code"], "CANCELLED")
        events = json.loads((self.work / "artifacts/timeline.json").read_text())["events"]
        self.assertIn("CANCELLED", [row.get("failureCode") for row in events])
        self.assertTrue(rec["terminated"])
        self.assertTrue(rec["device_exited"])

        # Cleanup failure upgrades passed run to exit 4
        mods_clean = self._install_fake_peer_modules(scenario_def=scene, device_cleanup="failed")
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods_clean):
                rep_clean = runner.execute(self.project, "scan-login", "fixed", self.base / "w-clean", lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep_clean["outcome"], "error")
        self.assertEqual(rep_clean["exitCode"], 4)
        self.assertEqual(rep_clean["cleanup"], "failed")
        self.assertEqual(rep_clean["failure"]["code"], "CLEANUP_FAILED")

    def test_invalid_variant_and_path_escape(self) -> None:
        rep_var = runner.execute(self.project, "scan-login", "invalid", self.work, lambda: False, lambda _: None)
        self.assertEqual(rep_var["exitCode"], 2)
        self.assertEqual(rep_var["failure"]["code"], "INVALID_VARIANT")

        bad_scene = {
            "version": 1, "name": "escape", "app": {"path": "../outside.xcodeproj", "scheme": "Bad"},
            "camera": "qr", "network": {"status": 200}, "steps": [{"tap": "scanButton"}],
        }
        mods = self._install_fake_peer_modules(scenario_def=bad_scene)
        with _fake_peers(mods):
            rep_esc = runner.execute(self.project, "escape", "fixed", self.base / "w-esc", lambda: False, lambda _: None)
        self.assertEqual(rep_esc["exitCode"], 2)
        self.assertEqual(rep_esc["failure"]["code"], "INVALID_SCENARIO")

    def test_visibility_budget_stops_polling_after_last_negative_snapshot(self) -> None:
        now = [0.0]

        def exhaust_budget(deadline):
            now[0] = deadline

        with mock.patch.object(runner.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(runner, "_poll_sleep", side_effect=exhaust_budget), \
                mock.patch.object(runner, "_ui_request", return_value={"visible": ["other"]}) as snapshot:
            self.assertEqual(runner._wait_visible(self.work, "retry", True, 0.4, lambda: False, 1),
                             (False, ["other"]))
            snapshot.assert_called_once()
            self.assertEqual(snapshot.call_args.args[-2], runner.DEFAULT_UI_TIMEOUT)

    def test_pre_tap_visibility_failure_and_camera_error(self) -> None:
        scene = {
            "version": 1, "name": "missing-btn", "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr", "network": {"status": 200}, "steps": [{"tap": "nonExistentButton"}, {"play": "camera"}],
        }
        rec: Dict[str, Any] = {}
        mods = self._install_fake_peer_modules(scenario_def=scene, records=rec)
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods):
                rep = runner.execute(self.project, "missing-btn", "fixed", self.work, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep["outcome"], "failed", rep.get("failure"))
        self.assertEqual(rep["exitCode"], 1)
        self.assertEqual(rep["failure"]["code"], "ASSERTION_FAILED")
        self.assertEqual(rec["app_runtime"].tapped, [])

        # Camera plugin error
        cam_docs = self.base / "cam-err-docs"
        cam_docs.mkdir()
        runner._atomic_write_json(cam_docs / "apploop-camera.json", {"ready": False, "delivered": 0, "error": "camera fault at /tmp/secret/a"})
        with self.assertRaises(runner._RunnerError) as ctx:
            runner._wait_camera(cam_docs, lambda s: bool(s.get("ready")), 0.2, lambda: False, "CAMERA_NOT_READY", "not ready", 2)
        self.assertEqual(ctx.exception.code, "CAMERA_ERROR")
        self.assertNotIn("/tmp/secret", ctx.exception.message)

    def test_smoke_dispatch_and_collision_rejection(self) -> None:
        mods = self._install_fake_peer_modules(scenarios_list=[{"name": "scan-login"}])
        mods["apploop.smoke"].list_scenarios = lambda proj: [{"name": "ios-smoke", "description": "smoke"}]
        mods["apploop.smoke"].match = lambda proj, name: name == "ios-smoke"
        called: Dict[str, Any] = {}
        mods["apploop.smoke"].execute = lambda proj, scen, var, w, canc, prog: (called.setdefault("args", (proj, scen, var, w)), {"scenario": scen, "outcome": "passed", "exitCode": 0, "cleanup": "complete", "failure": None, "assertions": [], "inputs": {}, "unverified": []})[1]
        with _fake_peers(mods):
            names = [s["name"] for s in runner.list_scenarios(self.project)]
            self.assertIn("ios-smoke", names)
            rep = runner.execute(self.project, "ios-smoke", "fixed", self.work, lambda: False, lambda _: None)
        self.assertEqual(rep["outcome"], "passed")
        self.assertEqual(called["args"][1], "ios-smoke")

        # Collision in list_scenarios and execute
        mods["apploop.smoke"].list_scenarios = lambda proj: [{"name": "scan-login"}]
        mods["apploop.smoke"].match = lambda proj, name: name == "scan-login"
        with _fake_peers(mods):
            with self.assertRaises(ValueError):
                runner.list_scenarios(self.project)
            rep_col = runner.execute(self.project, "scan-login", "fixed", self.work, lambda: False, lambda _: None)
        self.assertEqual(rep_col["exitCode"], 2)
        self.assertEqual(rep_col["failure"]["code"], "SCENARIO_NAME_COLLISION")

    def test_delayed_duplicate_post_and_cancel_terminate_interrupted_and_build_diags(self) -> None:
        # Build diagnostics sanitized without tokens or absolute paths
        mods_b = self._install_fake_peer_modules(
            scenario_def={"version": 1, "name": "scan-login", "app": {"path": "@sample", "scheme": "ScanLogin"}, "camera": "qr", "network": {"status": 500}, "steps": [{"tap": "scanButton"}]},
            build_ok=False,
        )
        mods_b["apploop.build"].build = lambda *a, **kw: {
            "ok": False, "app": None, "bundleId": None, "exitCode": 3, "processExitCode": 3,
            "diagnostics": [{"file": "/Users/test-user/Secret/App.swift", "line": 42, "message": "Auth failed Bearer secret123 token=xyz"}],
        }
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods_b):
                rep_b = runner.execute(self.project, "scan-login", "fixed", self.work, lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep_b["exitCode"], 4)
        self.assertIn("App.swift:42", rep_b["failure"]["message"])
        self.assertNotIn("/Users/test-user", rep_b["failure"]["message"])
        self.assertNotIn("secret123", rep_b["failure"]["message"])
        self.assertNotIn("xyz", rep_b["failure"]["message"])

        # Delayed duplicate POST caught after UI assertions
        scene = {
            "version": 1, "name": "scan-login", "app": {"path": "@sample", "scheme": "ScanLogin"},
            "camera": "qr", "network": {"status": 500},
            "steps": [{"tap": "scanButton"}, {"play": "camera"}, {"expect": {"requests": 1}}, {"expect": {"visible": "retryButton"}}],
        }
        rec: Dict[str, Any] = {}
        mods_d = self._install_fake_peer_modules(scenario_def=scene, records=rec)
        orig_wait = runner._wait_visible

        def wait_and_dup(docs_dir: Path, elem: str, want: bool, timeout: float, canc: Any, step: int) -> Any:
            res = orig_wait(docs_dir, elem, want, timeout, canc, step)
            if elem == "retryButton":
                srv = _FakeLoginServer._registry[rec["launch_env"]["APPLOOP_LOGIN_URL"]]
                srv.handle_post(json.dumps({"code": rec["app_runtime"].seen_code}).encode("utf-8"))
            return res

        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods_d), mock.patch.object(runner, "_wait_visible", side_effect=wait_and_dup):
                rep_d = runner.execute(self.project, "scan-login", "fixed", self.base / "w-dup", lambda: False, lambda _: None)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep_d["outcome"], "failed")
        self.assertEqual(rep_d["exitCode"], 1)
        self.assertTrue(any(a["name"] == "network_no_delayed_duplicate_post" and not a["passed"] for a in rep_d["assertions"]))

        # dev.terminate raising InterruptedError during cancellation still reports cleanup complete
        cancel_flag = {"now": False}
        mods_c = self._install_fake_peer_modules(scenario_def=scene)
        orig_dev_cls = mods_c["apploop.device"].Device

        class CancelTermDevice(orig_dev_cls):
            def terminate(self, bundle: str) -> None:
                super().terminate(bundle)
                raise InterruptedError("cancelled during terminate")

        mods_c["apploop.device"].Device = CancelTermDevice
        patches = self._patch_fast_timeouts()
        for p in patches:
            p.start()
        try:
            with _fake_peers(mods_c):
                rep_c = runner.execute(self.project, "scan-login", "fixed", self.base / "w-ct", lambda: cancel_flag["now"], lambda s: cancel_flag.__setitem__("now", True) if s == "run_steps" else None)
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(rep_c["outcome"], "cancelled")
        self.assertEqual(rep_c["exitCode"], 5)
        self.assertEqual(rep_c["cleanup"], "complete")


if __name__ == "__main__":
    unittest.main()

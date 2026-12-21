import json
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from apploop import review_capture, smoke, smoke_identity
from apploop.core import Engine
from apploop.session_protocol import SessionError


class SmokeIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.project = root / "project"
        self.work = root / "work"
        self.home = root / "home"
        self.app = self.work / "derived/Build/Products/Debug-iphonesimulator/Demo.app"
        self.documents = root / "container/Documents"
        self.documents.mkdir(parents=True)
        self.app.mkdir(parents=True)
        (self.project / "Demo.xcodeproj").mkdir(parents=True)
        self.config = self.project / ".apploop/smoke/login.json"
        self.config.parent.mkdir(parents=True)
        env = patch.dict("os.environ", APPLOOP_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.project_home = Engine(self.project).root
        self.project_home.mkdir(mode=0o700, parents=True)

    def run_case(self, steps, request, streams, *, launch=None, terminate=None, alive=None, phases=None):
        self.config.write_text(json.dumps({"version": 1, "app": {"path": "Demo.xcodeproj", "scheme": "Demo"},
                                           "steps": steps}))
        built = {"ok": True, "app": str(self.app), "bundleId": "dev.apploop.demo"}
        with ExitStack() as patches:
            patches.enter_context(patch.object(smoke.build, "build", return_value=built))
            patches.enter_context(patch.object(smoke, "_build_bridge"))
            patches.enter_context(patch.object(smoke, "TIMEOUT", 0.025))
            patches.enter_context(patch.object(smoke, "POLL_INTERVAL", 0.001))
            patches.enter_context(patch.object(smoke_identity, "RuntimeStream", side_effect=streams))
            patches.enter_context(patch.object(smoke.UI, "request", autospec=True, side_effect=request))
            simulator = patches.enter_context(patch.object(smoke.device, "Device")).return_value
            simulator.cleanup = "complete"
            simulator.install.return_value = self.documents
            simulator.data_container.return_value = self.documents.parent
            simulator.launch.return_value = 101
            simulator.launch.side_effect = launch
            simulator.terminate.side_effect = terminate
            patches.enter_context(patch.object(smoke, "alive", side_effect=alive, return_value=True))
            patches.enter_context(patch("apploop.app_exit.alive", side_effect=alive, return_value=True))
            report = smoke.execute(self.project, "login", "fixed", self.work, lambda: False,
                                   (phases if phases is not None else []).append)
        return report

    def stream(self, key, request):
        stream = MagicMock()
        stream.port = 12345
        stream.key = key
        stream.status.return_value = {"freshness": "fresh"}
        stream.request.side_effect = request
        return stream

    def test_failed_assertion_with_login_change_uses_fresh_receipts(self):
        alias = "fixture-account"
        phase = []
        states = ["signed-out", "signed-in"]

        def inspect(identity, operation, params, timeout):
            self.assertRegex(identity, r"^[0-9a-f]{32}$")
            self.assertEqual((operation, params), ("inspect", {}))
            self.assertGreater(timeout, 0)
            status = states.pop(0)
            self.assertEqual(phase[-1], "waiting_for_ui" if status == "signed-out" else "hittable")
            return {"login": {"status": status, "alias": alias if status == "signed-in" else None},
                    "storage": {"privateField": "neverStored"}}

        def ui_reply(_ui, _deadline, _action, _target=None):
            return {"ok": True, "ready": True, "visible": ["button"], "check": {"reason": "control_disabled"}}

        stream = self.stream("launch-one", inspect)
        report = self.run_case([{"tap": "button"}, {"expect": {"hittable": "button"}}],
                               ui_reply, [stream], phases=phase)
        snapshot = {"login": {"status": "signed-in", "alias": alias}, "storage": {}}
        card = review_capture.context(self.project_home, {}, {"snapshot": snapshot}, {})
        proof = card["runtime"]["accountProof"]
        other_project_home = Engine(self.project.parent / "other-project").root
        other_project_home.mkdir(mode=0o700)
        self.assertNotEqual(proof, review_capture._identity(other_project_home, alias))
        self.assertEqual(report["exitCode"], 1)
        self.assertEqual(report["failure"]["step"], 2)
        self.assertEqual(report["testIdentity"], {
            "version": 1, "before": {"status": "signed-out"},
            "after": {"status": "signed-in", "accountProof": proof}, "restarts": [],
        })
        self.assertEqual(states, [])
        stream.bind_pid.assert_called_once_with(101)
        stream.close.assert_called_once()
        artifacts = json.dumps(report) + (self.work / "artifacts/timeline.jsonl").read_text()
        for private in (alias, "neverStored", "privateField", stream.key):
            self.assertNotIn(private, artifacts)

    def test_restart_uses_distinct_lease_and_measures_new_process(self):
        active = None
        pids = iter((101, 102))
        first = self.stream("launch-one", [{"login": {"status": "signed-out"}}])
        last_snapshot = {"login": {"status": "signed-in", "alias": "restored-fixture"}}
        second = self.stream("launch-two", [last_snapshot, last_snapshot])

        def launch(_bundle, env, _dylibs):
            nonlocal active
            active = next(pids)
            if active == 102:
                first.close.assert_called_once()
            self.assertEqual(env["APPLOOP_RUNTIME"], "1")
            self.assertEqual(env["APPLOOP_STREAM_KEY"], first.key if active == 101 else second.key)
            return active

        def terminate(_bundle, *, strict):
            nonlocal active
            self.assertTrue(strict)
            active = None

        ready = {"ok": True, "ready": True, "visible": ["button"]}
        report = self.run_case([{"coldRestart": True}, {"expect": {"visible": "button"}}], lambda *_: ready,
                               [first, second], launch=launch, terminate=terminate, alive=lambda pid: pid == active)
        signed_in = {"status": "signed-in", "accountProof":
                     review_capture._identity(self.project_home, "restored-fixture")}
        self.assertEqual(report["outcome"], "passed")
        self.assertEqual(report["testIdentity"], {"version": 1, "before": {"status": "signed-out"},
                                                  "after": signed_in,
                                                  "restarts": [{"step": 1, "identity": signed_in}]})
        first.bind_pid.assert_called_once_with(101)
        second.bind_pid.assert_called_once_with(102)
        second.close.assert_called_once()
        self.assertEqual(first.request.call_count, 1)
        self.assertEqual(second.request.call_count, 2)

    def test_listener_unavailable_keeps_passing_smoke_and_records_unknown(self):
        ready = {"ok": True, "ready": True, "visible": ["button"]}

        def launch(_bundle, env, _dylibs):
            self.assertNotIn("APPLOOP_RUNTIME", env)
            return 101

        report = self.run_case([{"expect": {"hittable": "button"}}],
                               lambda *_: {**ready, "check": {"reason": "hittable"}},
                               [SessionError("SDK_UNAVAILABLE", "SDK missing", 3)], launch=launch)
        self.assertEqual(report["outcome"], "passed")
        self.assertEqual(report["testIdentity"], {"version": 1, "before": {"status": "unknown"},
                                                  "after": {"status": "unknown"}, "restarts": []})

    def test_cached_or_unregistered_identity_is_unknown(self):
        observer = smoke_identity.SmokeIdentity(self.project, "dev.apploop.demo")
        observer.stream = self.stream("launch-one", [
            {"login": {"status": "expired", "alias": "fixture-account"}},
            {"login": {"status": "signed-in", "alias": None}},
            {"login": {"status": "signed-in", "alias": "private@example.test"}},
        ])
        for _ in range(3):
            self.assertEqual(observer.sample(lambda: False), {"status": "unknown"})
        observer.stream.request.reset_mock()
        observer.stream.status.return_value = {"freshness": "stale"}
        observer.stream.snapshot.return_value = {"snapshot": {"login": {"status": "signed-out"}}}
        with patch.object(smoke_identity, "_SAMPLE_TIMEOUT", 0.025):
            self.assertEqual(observer.sample(lambda: False), {"status": "unknown"})
        observer.stream.request.assert_not_called()
        observer.stream.snapshot.assert_not_called()
        self.assertFalse((self.project_home / "reviews").exists())

    def test_dead_app_keeps_crash_classification_and_never_reuses_before(self):
        running = True
        stream = self.stream("launch-one", [{"login": {"status": "signed-out"}}])

        def reply(_ui, _deadline, action, _target=None):
            nonlocal running
            if action == "hittable":
                running = False
            return {"ok": True, "ready": True, "visible": ["button"], "check": {"reason": "hittable"}}

        with patch.object(smoke.Launch, "diagnose", return_value={"code": "APP_EXITED", "message": "App exited"}):
            report = self.run_case([{"expect": {"hittable": "button"}}], reply, [stream], alive=lambda _: running)
        self.assertEqual(report["failure"]["code"], "APP_EXITED")
        self.assertEqual(report["testIdentity"]["before"], {"status": "signed-out"})
        self.assertEqual(report["testIdentity"]["after"], {"status": "unknown"})
        self.assertEqual(stream.request.call_count, 1)

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from apploop import core, device


_FAKE_RUNNER = """
import os
import time


def doctor(project):
    return {"exitCode": 0}


def list_scenarios(project):
    return [{"name": "test"}, {"name": "wait"}]


def execute(project, scenario, variant, work, cancelled, progress):
    (work / "pid").write_text(str(os.getpid()))
    progress("fake runner started")
    while scenario == "wait" and not cancelled():
        time.sleep(0.02)
    (work / "cleaned").touch()
    artifacts = work / "artifacts"
    artifacts.mkdir()
    (artifacts / "test.txt").write_text("evidence")
    (artifacts / "link").symlink_to("../pid")
    os.link(work / "pid", artifacts / "hardlink")
    os.mkfifo(artifacts / "pipe")
    return {
        "scenario": scenario, "outcome": "cancelled" if cancelled() else "passed",
        "exitCode": 5 if cancelled() else 0, "cleanup": "complete",
        "failure": None, "assertions": [], "inputs": {}, "unverified": [],
    }
"""


class CoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.project = directory / "project"
        self.project.mkdir()
        home = directory / "home"
        package = directory / "apploop"
        package.mkdir()
        # Import the installed provider registry, substituting only the test runner.
        for source in Path(core.__file__).parent.glob("*.py"):
            if source.name != "runner.py":
                shutil.copyfile(source, package / source.name)
        (package / "runner.py").write_text(_FAKE_RUNNER)

        # The parent uses an in-memory runner with the same discovery helpers.
        # The detached worker imports the fixture from the isolated installation.
        import types
        runner = types.ModuleType("apploop.runner")
        exec(_FAKE_RUNNER, vars(runner))
        self.runner = runner
        patches = (
            patch.dict(os.environ, {"APPLOOP_HOME": str(home)}),
            patch.dict("sys.modules", {"apploop.runner": runner}),
            patch.object(core, "__file__", str(package / "core.py")),
        )
        for fixture in patches:
            fixture.start()
            self.addCleanup(fixture.stop)
        self.engine = core.Engine(self.project)
        self.runs = []
        self.addCleanup(self._settle)

    def call(self, name, **args):
        return self.engine.call("apploop_" + name, args)

    def _settle(self):
        for run_id in self.runs:
            self.call("run_cancel", runId=run_id, requestId="settle-" + run_id)
            self._poll(run_id, lambda status: status["done"])

    def _submit(self, scenario, request="submit"):
        accepted = self.call("scenario_run", scenario=scenario, requestId=request)
        self.assertFalse(accepted["done"])
        self.assertIsNone(accepted["exitCode"])
        self.runs.append(accepted["runId"])
        return accepted["runId"]

    def _poll(self, run_id, ready):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.call("run_status", runId=run_id)
            self.assertNotIn("error", status)
            if ready(status):
                return status
            time.sleep(0.02)
        self.fail(f"Run did not reach expected status: {status}")

    def test_reconnect_idempotency_artifact_and_project_scope(self):
        with ThreadPoolExecutor(max_workers=4) as threads:
            results = list(threads.map(lambda _: self.call(
                "scenario_run", scenario="test", requestId="shared"), range(4)))
        run_id = results[0]["runId"]
        self.runs.append(run_id)
        self.assertEqual({result["runId"] for result in results}, {run_id})
        self.assertEqual(self.call("scenario_run", scenario="test", requestId="shared",
                                   variant="buggy")["error"]["code"], "REQUEST_CONFLICT")
        self.engine = core.Engine(self.project)
        self.assertEqual(self._poll(run_id, lambda status: status["done"])["state"], "passed")
        report = self.call("run_report", runId=run_id)
        self.assertEqual(report["artifacts"], [{"id": "test.txt", "size": 8}])
        chunk = self.call("artifact_read", runId=run_id, artifactId="test.txt", offset=1, limit=3)
        self.assertEqual(base64.b64decode(chunk["data"]), b"vid")
        self.assertFalse(chunk["eof"])
        self.assertEqual(self.call("artifact_read", runId=run_id, artifactId="../pid")
                         ["error"]["code"], "ARTIFACT_NOT_FOUND")
        artifact = self.engine.root / run_id / "work" / "artifacts" / "test.txt"
        artifact.unlink()
        artifact.symlink_to("../pid")
        self.assertEqual(self.call("artifact_read", runId=run_id, artifactId="test.txt")
                         ["error"]["code"], "ARTIFACT_NOT_FOUND")
        self.assertEqual(stat.S_IMODE(self.engine.root.stat().st_mode), 0o700)
        state = self.engine.root / run_id / "state.json"
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        self.assertEqual(core.Engine(self.project / "other").call("apploop_run_status",
                         {"runId": run_id})["error"]["code"], "RUN_NOT_FOUND")

    def test_cancellation_records_cleanup_and_is_idempotent(self):
        run_id = self._submit("wait")
        self._poll(run_id, lambda status: status.get("progress") == "fake runner started")
        for _ in range(2):
            self.assertIn(self.call("run_cancel", runId=run_id, requestId="cancel")["state"],
                          ("cancelling", "cancelled"))
        self.assertEqual(self._poll(run_id, lambda status: status["done"])["exitCode"], 5)
        self.assertEqual(self.call("run_report", runId=run_id)["cleanup"], "complete")
        self.assertTrue((self.engine.root / run_id / "work" / "cleaned").is_file())

    def test_recovery_after_worker_killed(self):
        run_id = self._submit("wait")
        self._poll(run_id, lambda status: status.get("progress") == "fake runner started")
        pid = int((self.engine.root / run_id / "work" / "pid").read_text())
        os.kill(pid, signal.SIGKILL)
        self.assertEqual(self._poll(run_id, lambda status: status["done"])["exitCode"], 4)
        report = self.call("run_report", runId=run_id)
        self.assertEqual(report["failure"]["code"], "WORKER_LOST")
        self.assertEqual(report["cleanup"], "failed")

    def test_worker_recovery_disposes_of_owned_simulator_once(self):
        run_id = self._submit("wait")
        self._poll(run_id, lambda status: status.get("progress") == "fake runner started")
        work = self.engine.root / run_id / "work"
        pid = int((work / "pid").read_text())
        for name in ("derived", "providers", "tmp", "artifacts"):
            (work / name).mkdir()
            (work / name / "contents").write_text("data")
        (work / "tmp" / "artifact-link").symlink_to("../artifacts", target_is_directory=True)
        (work / "AppLoopUI.dylib").write_text("bridge")
        udid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
        owned = {"udid": udid, "name": "apploop-0123456789abcdef0123456789abcdef"}
        journal = work / device._DEVICE_JOURNAL
        core._atomic_json(journal, owned)
        inventory = {"devices": {"iOS": [owned, {"udid": "other", "name": owned["name"]}]}}

        with patch.object(device, "_run_simctl", side_effect=[
            (0, json.dumps(inventory), ""), (0, "", ""), (0, "", ""),
        ]) as simctl:
            self.assertFalse(self.call("run_status", runId=run_id)["done"])
            simctl.assert_not_called()
            os.kill(pid, signal.SIGKILL)
            self.assertEqual(self._poll(run_id, lambda status: status["done"])["exitCode"], 4)
            for _ in range(2):
                report = self.call("run_report", runId=run_id)
                self.assertEqual(report["failure"]["code"], "WORKER_LOST")
                self.assertEqual(report["cleanup"], "complete")
            self.assertEqual([call.args[0] for call in simctl.call_args_list], [
                ["list", "devices", "-j"], ["shutdown", udid], ["delete", udid],
            ])
        self.assertFalse(journal.exists())
        for name in ("derived", "providers", "tmp", "AppLoopUI.dylib"):
            self.assertFalse((work / name).exists())
        self.assertEqual((work / "artifacts" / "contents").read_text(), "data")
        self.assertEqual(report["artifacts"], [{"id": "contents", "size": 4}])

    def test_invalid_scenario_discovery_has_typed_error(self):
        with patch.object(self.runner, "list_scenarios", side_effect=ValueError("duplicate scenario name")):
            self.assertEqual(self.call("scenario_list")["error"]["code"], "INVALID_SCENARIO")
            self.assertEqual(self.call("scenario_run", scenario="test", requestId="id")
                             ["error"]["code"], "INVALID_SCENARIO")

    def test_schema_and_parent_run(self):
        for result in (
            self.call("scenario_run", scenario="test", requestId="id", project=str(self.project)),
            self.call("scenario_run", scenario="test", requestId="id", fresh=1),
            self.call("artifact_read", runId="one", artifactId="two", limit=True),
        ):
            self.assertEqual(result["error"]["code"], "INVALID_ARGUMENTS")
        self.assertEqual(self.call("scenario_run", scenario="test", requestId="id",
                                   parentRun="../another")["error"]["code"], "RUN_NOT_FOUND")
        self.assertEqual(self.call("describe")["projectId"], self.call("doctor")["projectId"])


if __name__ == "__main__":
    unittest.main()

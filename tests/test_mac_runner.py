import json
import os
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from apploop.extension_api import Fault
from apploop.mac_runner import _profile, _send, admin_root, handle, write_json
from apploop.mac_runner_receiver import _dispatch
from apploop.pool import leased


FIXTURE = Path(__file__).resolve().parents[1] / "integration/mac_runner/receiver-fixture"


class MacRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name).resolve()
        home = patch.dict(os.environ, HOME=str(self.directory))
        home.start()
        self.addCleanup(home.stop)
        self.project = self.directory / "project"
        self.project.mkdir()
        self.git("init", "--quiet")
        (self.project / "code.txt").write_text("reviewed source\n")
        self.git("add", "code.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=local@example.invalid",
                 "commit", "--quiet", "-m", "Reviewed")
        self.commit = self.git("rev-parse", "HEAD").strip()
        self.bare = self.directory / "approved.git"
        self.git("clone", "--quiet", "--bare", str(self.project), str(self.bare))
        self.root = admin_root()
        self.home = self.directory / "app-home"
        self.receiver = {"version": 1, "projects": {"demo": {
            "repository": str(self.bare),
            "profiles": {"preview": {"scenarios": ["offline-check"], "resources": ["runner"],
                                     "commits": [self.commit]}},
        }}}
        write_json(self.root / "receiver.json", self.receiver)
        self.client = {"version": 1, "projects": {"demo": {
            "path": str(self.project),
            "profiles": {"preview": {"transport": "local", "trust": "local-only", "launcher": str(FIXTURE)}},
        }}}
        write_json(self.root / "client.json", self.client)
        self.args = {"projectId": "demo", "profile": "preview", "commit": self.commit,
                     "scenario": "offline-check", "requestId": "verify-1"}

    def git(self, *args):
        return subprocess.check_output(
            ["/usr/bin/git", *args], cwd=self.project, text=True, stderr=subprocess.DEVNULL,
        )

    def tool(self, action, **args):
        return handle("runner_" + action, args, self.project, self.home)

    def finish(self, job_id):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = self.tool("report", jobId=job_id)
            if result["evidence"] is not None:
                return result
            time.sleep(0.05)
        self.fail("Runner did not finish")

    def test_local_receiver_runs_offline_check_and_replays(self):
        with patch.dict(os.environ, APPLOOP_HOME="/invalid-host-path", APPLOOP_TEST_SECRET="never-passed"):
            with ThreadPoolExecutor(max_workers=2) as clients:
                submissions = [clients.submit(self.tool, "submit", **self.args) for _ in range(2)]
                started, replayed = sorted((item.result() for item in submissions), key=lambda item: item["replayed"])
            self.assertFalse(started["replayed"])
            self.assertTrue(replayed["replayed"])
            self.assertEqual(started["state"], "queued")
            job_id = started["jobId"]
            self.assertEqual(replayed["jobId"], job_id)
            result = self.finish(job_id)
        self.assertEqual((result["state"], result["exitCode"], result["cleanup"]), ("passed", 0, "complete"))
        self.assertEqual(result["evidence"]["assertions"], [
            {"index": index, "passed": True} for index in range(1, 6)
        ])
        self.assertNotIn(str(self.directory), json.dumps(result))
        self.assertFalse((self.root / "state/jobs" / job_id / "work").exists())
        replay = self.tool("submit", **self.args)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["jobId"], job_id)
        self.assertEqual(self.tool("cancel", jobId=job_id)["state"], "passed")
        with self.assertRaises(Fault) as conflict:
            self.tool("submit", **dict(self.args, scenario="some-other-scenario"))
        self.assertEqual(conflict.exception.code, "RUNNER_REQUEST_CONFLICT")

    def test_busy_slot_is_unavailable(self):
        with leased(self.root / "state", ["runner"], job_id="other-job"):
            started = self.tool("submit", **self.args)
            self.assertEqual(self.finish(started["jobId"])["evidence"]["failureCode"], "RUNNER_SLOT_BUSY")
            result = self.tool("report", jobId=started["jobId"])
            self.assertEqual((result["state"], result["exitCode"]), ("unavailable", 3))

    def test_invalid_input_and_approval(self):
        for change, code in (
            ({"scenario": "../run"}, "INVALID_ARGUMENTS"),
            ({"scenario": "other"}, "RUNNER_NOT_APPROVED"),
            ({"profile": "-oProxyCommand"}, "INVALID_ARGUMENTS"),
            ({"commit": "main"}, "INVALID_ARGUMENTS"),
            ({"remoteCommand": "whoami"}, "INVALID_ARGUMENTS"),
        ):
            with self.subTest(change=change), self.assertRaises(Fault) as fault:
                self.tool("submit", **dict(self.args, **change))
            self.assertEqual(fault.exception.code, code)
        (self.project / "untracked").touch()
        with self.assertRaises(Fault) as dirty:
            self.tool("submit", **self.args)
        self.assertEqual(dirty.exception.code, "RUNNER_DIRTY_SOURCE")

    def test_receiver_rejects_an_unreviewed_clean_commit(self):
        self.git("-c", "user.name=Test", "-c", "user.email=local@example.invalid",
                 "commit", "--quiet", "--allow-empty", "-m", "Unreviewed")
        head = self.git("rev-parse", "HEAD").strip()
        with self.assertRaises(Fault) as rejected:
            self.tool("submit", **dict(self.args, commit=head))
        self.assertEqual(rejected.exception.code, "RUNNER_NOT_APPROVED")
        self.assertFalse((self.root / "state/jobs").exists())

    def test_missing_configuration_denies_work(self):
        (self.root / "client.json").unlink()
        with self.assertRaises(Fault) as fault:
            self.tool("submit", **self.args)
        self.assertEqual(fault.exception.code, "RUNNER_UNCONFIGURED")
        self.assertFalse((self.root / "state").exists())

    def start_controlled_worker(self):
        original_popen = subprocess.Popen
        workers = []
        ready = self.directory / "scenario-ready"

        def start(command, **kwargs):
            injected = (
                "from pathlib import Path\n"
                "import time\n"
                "from apploop import runner\n"
                "def wait_for_cancel(*args):\n"
                f"    Path({str(ready)!r}).touch()\n"
                "    while not args[-2]():\n"
                "        time.sleep(0.025)\n"
                "    return {'exitCode': 4, 'cleanup': 'complete'}\n"
                "runner.execute = wait_for_cancel\n"
            )
            command = list(command)
            before, worker = command[3].split("from apploop.mac_runner_receiver", maxsplit=1)
            command[3] = before + "\n" + injected + "from apploop.mac_runner_receiver" + worker
            process = original_popen(command, **kwargs)
            workers.append(process)

            def stop():
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

            self.addCleanup(stop)
            return process

        with patch("apploop.mac_runner_receiver.subprocess.Popen", side_effect=start):
            result = _dispatch(self.root, self.receiver, "runner_submit", self.args)
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline and workers[0].poll() is None:
            time.sleep(0.025)
        self.assertTrue(ready.exists(), "Controlled scenario did not start")
        job_id = result["jobId"]
        write_json(self.home / "runner-routes" / (job_id + ".json"), {
            "projectId": "demo", "profile": "preview",
        })
        return job_id, workers[0]

    def test_real_worker_observes_cancellation_over_stdio(self):
        job_id, worker = self.start_controlled_worker()
        self.assertTrue(self.tool("cancel", jobId=job_id)["cancelRequested"])
        report = self.finish(job_id)
        self.assertEqual(report["state"], "cancelled")
        self.assertEqual(report["evidence"]["failureCode"], "RUNNER_CANCELLED")
        self.assertEqual(report["cleanup"], "complete")
        self.assertEqual(worker.wait(timeout=5), 0)
        with leased(self.root / "state", ["runner"], job_id="another-job") as lease:
            self.assertTrue(lease.valid())

    def test_lost_worker_cleans_workspace_without_claiming_device_cleanup(self):
        job_id, worker = self.start_controlled_worker()
        work = self.root / "state/jobs" / job_id / "work"
        self.assertTrue((work / "source/code.txt").exists())
        worker.kill()
        worker.wait(timeout=5)
        report = self.finish(job_id)
        self.assertEqual(report["state"], "unavailable")
        self.assertEqual(report["evidence"]["failureCode"], "RUNNER_WORKER_LOST")
        self.assertEqual(report["cleanup"], "incomplete")
        self.assertFalse(work.exists())

    def test_invalid_peer_response_has_bounded_generic_diagnostic(self):
        faults = [
            (1, b"host-secret"), (0, b"{}"), (0, b"too-long"),
            (0, b'{"version":1,"result":{"jobId":"invalid"}}'),
            (0, b'{"version":1,"error":null}'),
        ]
        for response in faults:
            with self.subTest(response=response), patch("apploop.mac_runner.bounded_command", return_value=response):
                with self.assertRaises(Fault) as fault:
                    _send(["/unused"], self.root, "runner_submit", self.args)
                self.assertEqual(fault.exception.code, "RUNNER_TRANSPORT_UNAVAILABLE")
                self.assertNotIn("host-secret", str(fault.exception))

    def test_ssh_argv_uses_administrator_alias_and_fixed_receiver(self):
        settings = self.client["projects"]["demo"]["profiles"]["preview"]
        settings.clear()
        settings.update(transport="ssh", alias="mac-approved")
        (self.root / "ssh_config").write_text("Host mac-approved\n HostName 127.0.0.1\n")
        argv = _profile(self.root, self.client, self.project, "demo", "preview")
        self.assertEqual(argv[-3:], ["--", "mac-approved", "apploop runner-receive"])
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes",
                       "PermitLocalCommand=no", "ProxyCommand=none", "ControlPath=none"):
            self.assertIn(option, argv)

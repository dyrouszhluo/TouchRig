import json
import os
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, Mock, patch

from apploop import smoke


class SmokeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "Demo.xcodeproj").mkdir()
        self.app = {"path": "Demo.xcodeproj", "scheme": "Demo"}
        self.work = self.root / "work"
        self.work.mkdir()

    def config(self, **overrides):
        directory = self.project / ".apploop" / "smoke"
        directory.mkdir(parents=True, exist_ok=True)
        value = {"version": 1, "app": self.app, "steps": [
            {"expect": {"visible": "loginButton"}},
            {"tap": "loginButton"},
            {"expect": {"absent": "loginButton"}},
        ]}
        value.update(overrides)
        (directory / "login-smoke.json").write_text(json.dumps(value), encoding="utf-8")

    def run_smoke(self, scenario="login-smoke", cancelled=lambda: False):
        return smoke.execute(self.project, scenario, "fixed", self.work, cancelled, lambda phase: None)

    def check_driver(self, reply, *, xcuitest=False):
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(smoke.build, "build", return_value=built))
            bridge = stack.enter_context(patch.object(smoke, "_build_bridge"))
            stack.enter_context(patch.object(smoke, "TIMEOUT", 0.02))
            stack.enter_context(patch.object(smoke, "POLL_INTERVAL", 0.001))
            simulator = stack.enter_context(patch.object(smoke.device, "Device")).return_value
            simulator.cleanup = "complete"
            simulator.launch.return_value = os.getpid()
            session = stack.enter_context(patch.object(smoke, "XCUISession"))
            if xcuitest:
                request = session.return_value.__enter__.return_value.request
                request.side_effect = reply
            else:
                request = stack.enter_context(patch.object(
                    smoke.UI, "request", side_effect=lambda _, action, target=None: reply(action, target)
                ))
            report = self.run_smoke()
            if xcuitest:
                bridge.assert_not_called()
            else:
                session.assert_not_called()
            return report, request

    def test_discovery_and_ambiguous_scheme(self):
        self.config()
        self.assertEqual([entry["name"] for entry in smoke.list_scenarios(self.project)],
                         ["ios-smoke", "login-smoke"])
        with patch.object(smoke.build, "discover", return_value=[self.app, self.app]):
            self.assertEqual(self.run_smoke("ios-smoke")["exitCode"], 2)

    def test_inventory_checks_nested_containers_without_xcodebuild(self):
        (self.project / "Demo.xcodeproj").rmdir()
        (self.project / "DerivedData" / "Ignored.xcodeproj").mkdir(parents=True)
        external = self.root / "Other.xcodeproj"
        external.mkdir()
        (self.project / "Escaped.xcodeproj").symlink_to(external)
        with patch.object(smoke.build, "_schemes_from_xcodebuild") as xcodebuild:
            self.assertEqual(smoke.list_scenarios(self.project), [])
            (self.project / "apps" / "Nested.xcworkspace").mkdir(parents=True)
            self.assertEqual([item["name"] for item in smoke.list_scenarios(self.project)], ["ios-smoke"])
            xcodebuild.assert_not_called()

    def test_strict_config_and_containment(self):
        external = self.root / "Other.xcodeproj"
        external.mkdir()
        (self.project / "Link.xcodeproj").symlink_to(external)
        for overrides in (
            {"app": {"path": str(external), "scheme": "Demo"}},
            {"app": {"path": "Link.xcodeproj", "scheme": "Demo"}},
            {"steps": [{"tap": "loginButton", "play": "camera"}]},
            {"steps": [{"expect": {"visible": "login", "absent": "retry"}}]},
            {"steps": [{"expect": {"hittable": []}}]},
            {"steps": [{"coldRestart": 1}]},
            {"steps": [{"coldRestart": False}]},
            {"steps": [{"coldRestart": True, "tap": "loginButton"}]},
            {"driver": "xcuitest", "steps": [{"coldRestart": True}]},
            {"steps": [{"typeText": {"target": "", "text": "fixture"}}]},
            {"steps": [{"typeText": {"target": "field", "text": "bad\nline"}}]},
            {"steps": [{"typeText": {"target": "field", "text": "x" * 257}}]},
            {"steps": [{"typeText": {"target": "field", "text": ""}}]},
            {"steps": [{"typeText": {"target": "field", "text": True}}]},
            {"steps": [{"swipe": {"target": "feed", "direction": "diagonal"}}]},
            {"steps": [{"swipe": {"target": "feed", "direction": "up", "duration": 2}}]},
            {"steps": [{"swipe": {"target": "feed"}}]},
            {"steps": [{"swipe": {"target": "feed", "direction": "up"}},
                       {"expect": {"notTruncated": "pageTitle"}}]},
            {"driver": "xcuitest", "steps": [{"expect": {"notTruncated": "pageTitle"}}]},
            {"allowScreenshot": 1},
            {"driver": "invalid"},
            {"version": True},
            {"network": {}},
        ):
            with self.subTest(overrides=overrides):
                self.config(**overrides)
                with patch.object(smoke.build, "build") as build:
                    self.assertEqual(self.run_smoke()["exitCode"], 2)
                    build.assert_not_called()

    def test_unready_empty_snapshot_cannot_pass(self):
        ui = smoke.UI(self.work, lambda: False)
        with patch.object(ui, "request", return_value={"ok": True, "visible": [], "ready": False}), \
                patch.object(smoke.time, "monotonic", side_effect=[0, 0, 16]), \
                patch.object(smoke.time, "sleep"):
            with self.assertRaisesRegex(smoke.SmokeFailure, "foreground UI snapshot"):
                ui.wait(lambda visible: not visible)

    def test_hittable_failure_never_switches_drivers_or_taps(self):
        target = "privateButtonIdentifier"
        self.config(steps=[{"expect": {"hittable": target}}, {"tap": target}])
        for reason in ("intercepted", "interaction_disabled", "control_disabled", "outside_hit_region"):
            with self.subTest(reason=reason):
                def reply(action, _target):
                    response = {"ok": True, "ready": True, "visible": [target]}
                    if action == "hittable":
                        response["check"] = {"reason": reason, "blockedBy": "PrivateViewClass"}
                    return response

                report, request = self.check_driver(reply)
                self.assertEqual(report["failure"]["step"], 1)
                self.assertEqual(report["exitCode"], 1)
                self.assertEqual(report["inputs"]["driver"], "in-process")
                self.assertEqual(report["assertions"][-1]["details"], {"status": "failed", "reason": reason})
                self.assertNotIn(target, json.dumps(report))
                self.assertNotIn("PrivateViewClass", json.dumps(report))
                self.assertEqual(request.call_args_list[0].args[1], "snapshot")
                self.assertTrue(all(call.args[1:] == ("hittable", target) for call in request.call_args_list[1:]))

    def test_not_truncated_exports_only_layout_measurements(self):
        target = "privateLabelIdentifier"
        self.config(steps=[{"expect": {"notTruncated": target}}])
        for reason, available, status, exit_code in (
            ("text_fits", 356, "passed", 0),
            ("text_overflows", 164, "failed", 1),
            ("font_adjustment", 164, "indeterminate", 1),
        ):
            with self.subTest(reason=reason):
                def reply(action, _target):
                    response = {"ok": True, "ready": True, "visible": [target]}
                    if action == "notTruncated":
                        response["check"] = {"reason": reason, "availableWidth": available,
                                             "requiredWidth": 226, "text": "Private Title"}
                    return response

                report, request = self.check_driver(reply)
                self.assertEqual(report["exitCode"], exit_code)
                self.assertEqual(report["assertions"][-1]["details"], {
                    "status": status, "reason": reason, "availableWidth": available, "requiredWidth": 226,
                })
                self.assertNotIn(target, json.dumps(report))
                self.assertNotIn("Private Title", json.dumps(report))
                self.assertEqual(request.call_args.args[1:], ("notTruncated", target))

    def test_missing_invalid_and_inconsistent_check_evidence_cannot_pass(self):
        self.config(steps=[{"expect": {"notTruncated": "pageTitle"}}])
        for evidence in (None, {"reason": "text_fits"}, {"reason": "text_fits", "availableWidth": 100,
                                                        "requiredWidth": 200}):
            with self.subTest(evidence=evidence):
                response = {"ok": True, "ready": True, "visible": ["pageTitle"], "check": evidence}
                report, _ = self.check_driver(lambda *_: response)
                self.assertEqual(report["failure"]["code"], "ui_unavailable")
                self.assertEqual(report["exitCode"], 4)
                self.assertEqual(len(report["assertions"]), 1)

    def test_explicit_xcuitest_uses_hit_check_instead_of_visibility(self):
        self.config(driver="xcuitest", steps=[{"expect": {"hittable": "button"}}])

        def reply(action, target=None):
            response = {"ok": True, "ready": True, "visible": ["button"]}
            if action == "hittable":
                self.assertEqual(target, "button")
                response["check"] = {"reason": "not_hittable"}
            return response

        report, request = self.check_driver(reply, xcuitest=True)
        self.assertEqual(report["exitCode"], 1)
        self.assertEqual(report["assertions"][-1]["details"], {"status": "failed", "reason": "not_hittable"})
        self.assertEqual(request.call_args.args, ("hittable", "button"))

    def test_input_actions_select_xcuitest_and_execute_once(self):
        fixture = "Synthetic sample 样本"
        self.config(steps=[{"typeText": {"target": "field", "text": fixture}},
                           {"swipe": {"target": "feed", "direction": "up"}},
                           {"expect": {"visible": "result"}}])
        ready = {"ok": True, "ready": True, "visible": ["field", "feed", "result"]}
        report, request = self.check_driver(lambda *_, **__: ready, xcuitest=True)
        self.assertEqual(report["exitCode"], 0)
        self.assertTrue(smoke.acceptance.valid_evidence(report))
        self.assertEqual(report["acceptance"]["driverPolicy"], "xcuitest")
        self.assertEqual(request.call_args_list, [
            call("snapshot", None), call("snapshot", None), call("typeText", "field", text=fixture),
            call("snapshot", None), call("swipe", "feed", direction="up"), call("snapshot", None),
        ])
        self.assertNotIn(fixture, json.dumps(report, ensure_ascii=False))
        timeline = (self.work / "artifacts" / "timeline.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(fixture, timeline)
        self.assertEqual([json.loads(line)["phase"] for line in timeline.splitlines()].count("typeText"), 1)

    def test_failed_action_stops_before_next_step(self):
        self.config(steps=[{"typeText": {"target": "field", "text": "sample"}},
                           {"expect": {"visible": "result"}}])

        def reply(action, *_args, **_kwargs):
            return {"ok": action != "typeText", "ready": True, "visible": ["field"], "error": "sample"}

        report, request = self.check_driver(reply, xcuitest=True)
        self.assertEqual(report["exitCode"], 1)
        self.assertEqual(report["failure"]["step"], 1)
        self.assertNotIn("sample", json.dumps(report))
        self.assertEqual(request.call_args_list, [
            call("snapshot", None), call("snapshot", None), call("typeText", "field", text="sample"),
        ])

    def test_xcuitest_input_action_wire_format(self):
        session = smoke.XCUISession("12345678-1234-1234-1234-1234567890ab", "dev.apploop.demo",
                                    self.work, lambda: False)
        session._server = Mock()
        session._connection = Mock()
        with patch.object(session, "_read_line", return_value=b'{"ok":true,"ready":true,"visible":[]}'):
            with self.assertRaises(ValueError):
                session.request("typeText", "field", text="line\nbreak")
            session._connection.sendall.assert_not_called()
            self.assertTrue(session.request("typeText", "field", text="样本")["ok"])
            self.assertTrue(session.request("swipe", "feed", direction="left")["ok"])
        self.assertEqual([json.loads(item.args[0]) for item in session._connection.sendall.call_args_list], [
            {"action": "typeText", "target": "field", "text": "样本"},
            {"action": "swipe", "target": "feed", "direction": "left"},
        ])

    def test_check_runs_against_private_debug_build(self):
        self.config(allowScreenshot=True)
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        bundle = "dev.apploop.smoke"
        build = {"ok": True, "app": str(app), "bundleId": bundle, "exitCode": 0}
        replies = [
            {"ok": True, "ready": True, "visible": ["loginButton"]},
            {"ok": True, "ready": True, "visible": ["loginButton"]},
            {"ok": True, "ready": True, "visible": ["loginButton"]},
            {"ok": True, "visible": []},
            {"ok": True, "ready": True, "visible": []},
        ]
        with patch.object(smoke.build, "build", return_value=build), \
                patch.object(smoke, "_build_bridge"), patch.object(smoke.device, "Device") as device, \
                patch.object(smoke.UI, "request", side_effect=replies) as request:
            simulator = device.return_value
            simulator.cleanup = "complete"
            simulator.launch.return_value = os.getpid()
            simulator.screenshot.side_effect = lambda path: path.write_bytes(b"capture")
            report = self.run_smoke()
            self.assertEqual(report["exitCode"], 0)
            self.assertEqual(len(report["assertions"]), 4)
            self.assertEqual([args.args[1] for args in request.call_args_list],
                             ["snapshot", "snapshot", "snapshot", "tap", "snapshot"])
            simulator.install.assert_called_once_with(app, bundle)
            simulator.launch.assert_called_once()
            target, env, libraries = simulator.launch.call_args.args
            self.assertEqual((target, libraries), (bundle, [self.work / "AppLoopUI.dylib"]))
            self.assertEqual(env["APPLOOP_TARGET_BUNDLE"], bundle)
            self.assertEqual(env["APPLOOP_UI"], "1")
            simulator.__exit__.assert_called_once()
        self.assertEqual(report["inputs"]["driver"], "in-process")
        self.assertFalse((self.work / "derived").exists())
        self.assertTrue((self.work / "artifacts" / "smoke.png").is_file())
        self.assertTrue((self.work / "artifacts" / "timeline.jsonl").is_file())

    def test_xcuitest_selection_and_no_double_taps(self):
        empty = {"ok": True, "ready": True, "visible": []}
        found = {**empty, "visible": ["loginButton"]}
        for driver in ("auto", "xcuitest"):
            with self.subTest(driver=driver):
                self.config(driver=driver)
                app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
                app.mkdir(parents=True)
                built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
                with patch.object(smoke.build, "build", return_value=built), \
                        patch.object(smoke, "_build_bridge") as bridge, \
                        patch.object(smoke.device, "Device") as device, \
                        patch.object(smoke, "XCUISession") as session, \
                        patch.object(smoke.UI, "request", return_value=empty) as in_process:
                    simulator = device.return_value
                    simulator.cleanup = "complete"
                    simulator.launch.return_value = os.getpid()
                    runner = session.return_value.__enter__.return_value
                    runner.request.side_effect = [found, found, found, empty, empty]
                    report = self.run_smoke()
                self.assertEqual(report["exitCode"], 0)
                self.assertEqual(report["inputs"]["driver"], "xcuitest")
                self.assertEqual([call.args[0] for call in runner.request.call_args_list],
                                 ["snapshot", "snapshot", "snapshot", "tap", "snapshot"])
                session.assert_called_once()
                session.return_value.__exit__.assert_called_once()
                simulator.launch.assert_called_once()
                self.assertFalse((self.work / "derived").exists())
                if driver == "auto":
                    in_process.assert_called_once()
                    bridge.assert_called_once()
                else:
                    in_process.assert_not_called()
                    bridge.assert_not_called()

    def test_cold_restart_waits_for_exit_and_resets_the_bridge(self):
        self.config(steps=[{"tap": "button"}, {"coldRestart": True}, {"expect": {"visible": "saved"}}])
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        documents = self.work / "container" / "Documents"
        documents.mkdir(parents=True)
        mailbox = [documents / name for name in ("apploop-ui.in", "apploop-ui.out")]
        app_data = documents / "app-data"
        app_data.write_text("kept")
        bundle = "dev.apploop.demo"
        built = {"ok": True, "app": str(app), "bundleId": bundle}
        active_pid = 101
        pids = iter((101, 102))
        termination_pending = False
        old_exit_checked = False
        ui_after_launch = []

        def check_pid(pid, sig):
            nonlocal old_exit_checked
            self.assertEqual(sig, 0)
            if termination_pending and pid == 101 and active_pid == 101:
                if old_exit_checked:
                    raise ProcessLookupError
                old_exit_checked = True
            elif pid != active_pid:
                raise ProcessLookupError

        def terminate(target, *, strict):
            nonlocal termination_pending
            self.assertEqual(target, bundle)
            self.assertTrue(strict)
            self.assertEqual(active_pid, 101)
            self.assertTrue(all(path.exists() for path in mailbox))
            termination_pending = True

        def launch(target, env, dylibs):
            nonlocal active_pid
            active_pid = next(pids)
            if active_pid == 102:
                self.assertTrue(old_exit_checked)
                self.assertTrue(all(not path.exists() for path in mailbox))
                self.assertEqual(app_data.read_text(), "kept")
            return active_pid

        def reply(ui, deadline, action, target=None):
            ui_after_launch.append((active_pid, ui))
            for path in mailbox:
                path.write_text(action)
            return {"ok": True, "ready": True, "visible": ["button" if active_pid == 101 else "saved"]}

        with patch.object(smoke.build, "build", return_value=built), \
                patch.object(smoke, "_build_bridge"), patch.object(smoke.device, "Device") as device, \
                patch.object(smoke, "XCUISession") as xcuitest, \
                patch.object(smoke, "POLL_INTERVAL", 0.001), \
                patch.object(smoke.UI, "request", autospec=True, side_effect=reply), \
                patch("apploop.app_exit.has_exited", return_value=False), \
                patch("apploop.app_exit.os.kill", side_effect=check_pid):
            simulator = device.return_value
            simulator.cleanup = "complete"
            simulator.install.return_value = documents
            simulator.data_container.return_value = documents.parent
            simulator.launch.side_effect = launch
            simulator.terminate.side_effect = terminate
            report = self.run_smoke()
            simulator.install.assert_called_once_with(app, bundle)
            simulator.terminate.assert_called_once_with(bundle, strict=True)
            simulator.__exit__.assert_called_once()
            self.assertEqual(simulator.launch.call_count, 2)
            first_target, first_env, first_libraries = simulator.launch.call_args_list[0].args
            last_target, last_env, last_libraries = simulator.launch.call_args_list[1].args
            self.assertEqual((first_target, first_libraries), (last_target, last_libraries))
            self.assertEqual(first_env["APPLOOP_UI"], last_env["APPLOOP_UI"])
            self.assertNotEqual(first_env["APPLOOP_STREAM_KEY"], last_env["APPLOOP_STREAM_KEY"])
            xcuitest.assert_not_called()
        self.assertEqual(report["outcome"], "passed")
        self.assertTrue(smoke.acceptance.valid_evidence(report))
        self.assertEqual(report["assertions"][2]["details"], {
            "previousProcessExited": True, "distinctProcess": True, "sameDataContainer": True,
        })
        self.assertEqual([pid for pid, _ in ui_after_launch], [101, 101, 101, 102, 102])
        self.assertIsNot(ui_after_launch[2][1], ui_after_launch[3][1])

    def test_cold_restart_fails_closed_on_bad_lifecycle(self):
        self.config(steps=[{"coldRestart": True}, {"expect": {"visible": "saved"}}])
        documents = self.work / "container" / "Documents"
        documents.mkdir(parents=True)
        for failure, gone, data_path, launch_count in (
            ("restart_process_running", False, documents.parent, 1),
            ("restart_container_changed", True, self.work / "different", 1),
            ("target_pid_changed", True, documents.parent, 2),
        ):
            with self.subTest(failure=failure):
                app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
                app.mkdir(parents=True)
                built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
                terminated = False

                def terminate(*args, **kwargs):
                    nonlocal terminated
                    terminated = True

                def check_pid(*args):
                    if gone and terminated:
                        raise ProcessLookupError

                with patch.object(smoke.build, "build", return_value=built), \
                        patch.object(smoke, "_build_bridge"), patch.object(smoke.device, "Device") as device, \
                        patch.object(smoke, "TIMEOUT", 0.01), patch.object(smoke, "POLL_INTERVAL", 0.001), \
                        patch.object(smoke.UI, "request", return_value={"ok": True, "ready": True, "visible": []}), \
                        patch("apploop.app_exit.has_exited", return_value=False), \
                        patch("apploop.app_exit.os.kill", side_effect=check_pid):
                    simulator = device.return_value
                    simulator.cleanup = "complete"
                    simulator.install.return_value = documents
                    simulator.data_container.return_value = data_path
                    simulator.launch.return_value = 101
                    simulator.terminate.side_effect = terminate
                    report = self.run_smoke()
                    self.assertEqual(simulator.launch.call_count, launch_count)
                    simulator.__exit__.assert_called_once()
                self.assertEqual(report["exitCode"], 4)
                self.assertEqual(report["failure"]["code"], failure)
                self.assertEqual(report["failure"]["step"], 1)
                self.assertEqual(len(report["assertions"]), 1)

    def test_missing_id_on_both_drivers_fails_without_tapping(self):
        self.config(steps=[{"tap": "missing"}])
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
        snapshot = {"ok": True, "ready": True, "visible": ["other"]}
        with patch.object(smoke.build, "build", return_value=built), \
                patch.object(smoke, "_build_bridge"), patch.object(smoke.device, "Device") as device, \
                patch.object(smoke, "XCUISession") as session, \
                patch.object(smoke, "TIMEOUT", 0.01), patch.object(smoke, "POLL_INTERVAL", 0.001), \
                patch.object(smoke.UI, "request", return_value=snapshot) as in_process:
            simulator = device.return_value
            simulator.cleanup = "complete"
            simulator.launch.return_value = os.getpid()
            runner = session.return_value.__enter__.return_value
            runner.request.return_value = snapshot
            report = self.run_smoke()
        self.assertEqual(report["exitCode"], 1)
        self.assertEqual(report["failure"]["code"], "ui_assertion")
        self.assertTrue(all(call.args[1] == "snapshot" for call in in_process.call_args_list))
        self.assertTrue(all(call.args[0] == "snapshot" for call in runner.request.call_args_list))

    def test_pid_disappearance_is_execution_error(self):
        self.config()
        app = self.work / "derived" / "Build" / "Products" / "Debug-iphonesimulator" / "Demo.app"
        app.mkdir(parents=True)
        built = {"ok": True, "app": str(app), "bundleId": "dev.apploop.demo"}
        with patch.object(smoke.build, "build", return_value=built), \
                patch.object(smoke, "_build_bridge"), \
                patch.object(smoke.device, "Device") as device, \
                patch.object(smoke, "XCUISession"), \
                patch("apploop.app_exit.os.kill", side_effect=ProcessLookupError):
            simulator = device.return_value
            simulator.cleanup = "complete"
            simulator.launch.return_value = 123
            report = self.run_smoke()
        self.assertEqual(report["exitCode"], 4)
        self.assertEqual(report["failure"]["code"], "APP_EXITED")
        timeline = self.work / "artifacts" / "timeline.jsonl"
        self.assertEqual(json.loads(timeline.read_text().splitlines()[-1])["failureCode"], "APP_EXITED")
        self.assertNotIn("crash", report["failure"])
        simulator.launch.assert_called_once()
        simulator.__exit__.assert_called_once()
        self.assertFalse((self.work / "derived").exists())

    def test_reject_external_build_product_and_cancel(self):
        self.config()
        external = self.root / "Other.app"
        external.mkdir()
        build = {"ok": True, "app": str(external), "bundleId": "dev.smoke", "exitCode": 0}
        with patch.object(smoke.build, "build", return_value=build), \
                patch.object(smoke.device, "Device") as device:
            self.assertEqual(self.run_smoke()["failure"]["code"], "build_product")
            report = self.run_smoke(cancelled=lambda: True)
            self.assertEqual(report["exitCode"], 5)
            self.assertEqual(report["outcome"], "cancelled")
            self.assertEqual(report["failure"]["code"], "CANCELLED")
            device.assert_not_called()


if __name__ == "__main__":
    unittest.main()

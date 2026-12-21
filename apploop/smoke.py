"""Smoke checks for a local Debug iOS Simulator app."""

from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
import uuid

from . import acceptance, build, device, provenance, reports
from .app_exit import Launch, ProcessGone, alive
from .endpoint import Endpoint
from .process_control import signal_group
from .smoke_identity import SmokeIdentity, unknown
from .ui_checks import CHECK_REASONS, LAYOUT_CHECKS, check_evidence
from .xcui import INPUT_ACTIONS, XCUIError, XCUISession, validate_input_action

DEFAULT = "ios-smoke"
CONTAINERS = {".xcodeproj", ".xcworkspace"}
RESERVED = {DEFAULT, "offline-check", "scan-login", "scan-success", "scan-blank"}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
SCHEME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,127}\Z")
TIMEOUT = 15.0
POLL_INTERVAL = 0.1
MAX_JSON = 65536
BRIDGE = Path(__file__).resolve().parents[1] / "providers" / "ios-ui" / "build.sh"


class SmokeFailure(Exception):
    def __init__(self, code, message, exit_code):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def _config_dir(project):
    return project / ".apploop" / "smoke"


def _contained(path, root):
    return path.resolve().is_relative_to(root.resolve())


def _is_custom(scenario):
    return NAME.fullmatch(scenario) is not None and scenario not in RESERVED


def match(project, scenario):
    return scenario == DEFAULT or (
        _is_custom(scenario) and (_config_dir(project) / f"{scenario}.json").is_file()
    )


def list_scenarios(project):
    scenarios = []
    if not project.is_dir():
        return scenarios
    if build.has_xcode_container(project):
        scenarios.append({"name": DEFAULT, "description": "Build and launch a local iOS app"})
    configs = _config_dir(project)
    if _contained(configs, project):
        for file in sorted(configs.glob("*.json")):
            if _is_custom(file.stem) and file.is_file() and _contained(file, configs):
                scenarios.append({"name": file.stem, "description": "Run local iOS UI checks"})
    return scenarios


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _read_json(path):
    with path.open("rb") as file:
        data = file.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise ValueError("JSON size limit exceeded")
    return json.loads(data, object_pairs_hook=_unique_keys)


def _app(project, app):
    if not isinstance(app, dict) or app.keys() != {"path", "scheme"}:
        raise ValueError("Invalid smoke app selection")
    path, scheme = app["path"], app["scheme"]
    if not isinstance(path, str) or not path or "\0" in path:
        raise ValueError("Expected a project-relative Xcode path")
    relative = Path(path)
    full = project / relative
    if (relative.is_absolute() or ".." in relative.parts or relative.suffix not in CONTAINERS
            or not _contained(full, project) or not full.is_dir()):
        raise ValueError("Expected an existing Xcode project or workspace within the project")
    if not isinstance(scheme, str) or SCHEME.fullmatch(scheme) is None:
        raise ValueError("Invalid Xcode scheme name")
    return app


def _step(step):
    if not isinstance(step, dict) or len(step) != 1:
        raise ValueError("Each smoke step must have one action")
    if "testEndpoint" in step:
        if step["testEndpoint"] not in ("offline", "online"):
            raise ValueError("Expected testEndpoint offline or online")
        return "testEndpoint", step["testEndpoint"]
    if "coldRestart" in step:
        if step["coldRestart"] is not True:
            raise ValueError("Expected coldRestart to be true")
        return "coldRestart", None
    name, value = next(iter(step.items()))
    if name in INPUT_ACTIONS:
        arg = INPUT_ACTIONS[name]
        if not isinstance(value, dict) or value.keys() != {"target", arg}:
            raise ValueError(f"Expected target and {arg} for {name}")
        validate_input_action(name, value["target"], {arg: value[arg]})
        return name, value
    if "tap" in step:
        action, target = "tap", step["tap"]
    else:
        expect = step.get("expect")
        if not isinstance(expect, dict) or len(expect) != 1:
            raise ValueError("Expected tap, coldRestart, typeText, swipe, or one UI assertion")
        action, target = next(iter(expect.items()))
        if action not in {"visible", "absent"} | LAYOUT_CHECKS:
            raise ValueError("Expected visible, absent, hittable or notTruncated")
    if (not isinstance(target, str) or not target.strip() or len(target) > 256
            or not target.isprintable()):
        raise ValueError("Expected a printable accessibility identifier")
    return action, target


def _scenario(project, scenario):
    if scenario == DEFAULT:
        choices = build.discover(project)
        if len(choices) != 1:
            raise ValueError("Select an Xcode project and scheme in .apploop/smoke/NAME.json")
        return _app(project, choices[0]), [], False, "auto"
    configs = _config_dir(project)
    file = configs / f"{scenario}.json"
    if not _is_custom(scenario) or not _contained(configs, project) or not _contained(file, configs):
        raise ValueError("Invalid smoke scenario path")
    try:
        config = _read_json(file)
    except (OSError, ValueError) as exc:
        raise ValueError("Unable to read smoke scenario JSON") from exc
    required = {"version", "app", "steps"}
    if (not isinstance(config, dict) or not required <= config.keys()
            or config.keys() - required - {"allowScreenshot", "driver"}
            or type(config["version"]) is not int or config["version"] != 1):
        raise ValueError("Expected smoke schema version 1 with app and steps")
    steps = config["steps"]
    screenshot = config.get("allowScreenshot", False)
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100 or type(screenshot) is not bool:
        raise ValueError("Expected 1–100 steps and an optional boolean allowScreenshot")
    driver = config.get("driver", "auto")
    if driver not in ("auto", "xcuitest"):
        raise ValueError("Expected driver auto or xcuitest")
    actions = [_step(step) for step in steps]
    uses_input = any(action in INPUT_ACTIONS for action, _ in actions)
    if any(action == "notTruncated" for action, _ in actions):
        if uses_input:
            raise ValueError("notTruncated cannot be combined with typeText or swipe")
        if driver == "xcuitest":
            raise ValueError("notTruncated requires the in-process UIKit driver (driver auto)")
    if uses_input:
        driver = "xcuitest"
    if driver == "xcuitest" and any(action == "coldRestart" for action, _ in actions):
        raise ValueError("coldRestart requires the in-process UIKit driver (driver auto)")
    changes = [value for action, value in actions if action == "testEndpoint"]
    if changes and (driver == "xcuitest" or changes != ["offline", "online"] * (len(changes) // 2)):
        raise ValueError("Use paired testEndpoint offline/online transitions with the in-process driver")
    return _app(project, config["app"]), actions, screenshot, driver


def allow_fallback(steps, driver):
    return driver == "auto" and bool(steps) and not any(
        action in LAYOUT_CHECKS or action in ("coldRestart", "testEndpoint") for action, _ in steps
    )


def timeline_evidence(report):
    """Bind the smoke timeline to the installed build and configured case."""
    return {"startedAt": report["startedAt"], "specDigest": report["acceptance"]["specDigest"],
            "bundleId": report["inputs"]["bundleId"], "provenance": report["provenance"],
            **{key: report[key] for key in ("testIdentity", "screenProof") if key in report}}


def _check_cancelled(cancelled):
    if cancelled():
        raise InterruptedError


def _wait_for_exit(pid, cancelled):
    deadline = time.monotonic() + TIMEOUT
    while True:
        _check_cancelled(cancelled)
        if not alive(pid):
            return
        if time.monotonic() >= deadline:
            raise SmokeFailure("restart_process_running", "The previous app process did not terminate", 4)
        time.sleep(POLL_INTERVAL)


def _build_bridge(output, cancelled):
    with subprocess.Popen([str(BRIDGE), str(output)], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True) as process:
        deadline = time.monotonic() + 60
        while process.poll() is None:
            if cancelled() or time.monotonic() >= deadline:
                signal_group(process, signal.SIGKILL)
                _check_cancelled(cancelled)
                break
            time.sleep(POLL_INTERVAL)
    if process.returncode != 0 or not output.is_file():
        raise SmokeFailure("ui_bridge_build", "Could not compile the iOS UI bridge", 4)


class UI:
    def __init__(self, documents, cancelled):
        self.documents = documents
        self.cancelled = cancelled
        self.seen = set()

    def request(self, deadline, action, target=None):
        _check_cancelled(self.cancelled)
        token = uuid.uuid4().hex
        command = {"id": token, "action": action}
        if target is not None:
            command["target"] = target
        temporary = self.documents / f".apploop-ui-{token}"
        with temporary.open("x", encoding="utf-8") as file:
            json.dump(command, file)
        temporary.replace(self.documents / "apploop-ui.in")
        response = self.documents / "apploop-ui.out"
        while time.monotonic() < deadline:
            _check_cancelled(self.cancelled)
            try:
                data = _read_json(response) if response.is_file() and not response.is_symlink() else None
            except (OSError, ValueError):
                data = None
            if (isinstance(data, dict) and data.get("id") == token
                    and type(data.get("ok")) is bool and isinstance(data.get("visible"), list)
                    and all(isinstance(item, str) for item in data["visible"])):
                return data
            time.sleep(POLL_INTERVAL)
        return None

    def wait(self, condition, *, stop_if_empty=False):
        deadline = time.monotonic() + TIMEOUT
        observed = False
        while time.monotonic() < deadline:
            data = self.request(deadline, "snapshot")
            if data and data["ok"] and data.get("ready") is True:
                observed = True
                visible = data["visible"]
                self.seen.update(visible)
                if stop_if_empty and not visible and not self.seen:
                    return False
                if condition(visible):
                    return True
            time.sleep(POLL_INTERVAL)
        _check_cancelled(self.cancelled)
        if not observed:
            raise SmokeFailure("ui_unavailable", "The app did not return a foreground UI snapshot", 4)
        return False

    def check(self, action, target):
        deadline = time.monotonic() + TIMEOUT
        last = None
        while time.monotonic() < deadline:
            reply = self.request(deadline, action, target)
            if reply and reply["ok"] and reply.get("ready") is True:
                try:
                    last = check_evidence(action, reply.get("check"))
                except ValueError as exc:
                    raise SmokeFailure("ui_unavailable", str(exc), 4) from exc
                if last["status"] == "passed":
                    return last
            time.sleep(POLL_INTERVAL)
        _check_cancelled(self.cancelled)
        if last is None:
            raise SmokeFailure("ui_unavailable", "The app did not return a foreground UI check", 4)
        return last


class XCTestUI(UI):
    def __init__(self, session, cancelled):
        self.session = session
        self.cancelled = cancelled
        self.seen = set()

    def request(self, deadline, action, target=None, **arguments):
        return self.session.request(action, target, **arguments)


def execute(project, scenario, variant, work, cancelled, progress):
    report = {
        "scenario": scenario, "outcome": "passed", "exitCode": 0, "cleanup": "complete",
        "failure": None, "assertions": [], "inputs": {},
        "startedAt": time.time_ns() // 1_000_000,
        "unverified": ["Physical device behavior", "Backend and network behavior",
                       "UI behavior outside the configured checks"],
    }
    events = []
    started = time.monotonic()
    simulator = None
    step = 0
    work = work.resolve()
    artifacts = work / "artifacts"
    derived = work / "derived"

    def event(phase):
        events.append({"phase": phase, "step": step,
                       "elapsedMs": round((time.monotonic() - started) * 1000)})
        progress(phase)

    def fail(code, message, exit_code):
        report["outcome"] = {1: "failed", 5: "cancelled"}.get(exit_code, "error")
        report["exitCode"] = exit_code
        report["failure"] = {"code": code, "message": message, "step": step}

    def record_assertion(name, passed, message, **details):
        report["assertions"].append({
            "name": name, "passed": passed, "message": message, **details,
            "assertionId": acceptance.assertion_id(report["acceptance"]["specDigest"], step),
            "step": step, "driver": report["inputs"]["driver"],
        })

    try:
        _check_cancelled(cancelled)
        try:
            app_config, steps, allow_screenshot, driver = _scenario(project, scenario)
        except (ValueError, OSError, RuntimeError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Could not read smoke configuration"
            raise SmokeFailure("smoke_config", message, 2) from exc
        fallback = allow_fallback(steps, driver)
        report["acceptance"] = acceptance.smoke_spec(project, app_config, steps, driver, fallback)
        report["inputs"] = reports.redact({**app_config, "allowScreenshot": allow_screenshot,
                                            "variant": variant})
        if steps:
            report["testIdentity"] = {"version": 1, "before": unknown(), "after": unknown(), "restarts": []}
        event("building")
        before = provenance.tree_digest(project, source=True, cancelled=cancelled)
        _check_cancelled(cancelled)
        built = build.build(project, app_config["path"], app_config["scheme"], derived, variant, cancelled)
        if not built["ok"]:
            events[-1]["diagnosticCount"] = len(built.get("diagnostics", []))
            report["buildLocations"] = provenance.build_locations(built.get("diagnostics"), project)
            if type(built.get("processExitCode")) is int:
                report["processExitCode"] = built["processExitCode"]
            raise SmokeFailure("build_failed", "Xcode could not build a Debug Simulator app",
                               build.failure_exit_code(built))
        app = Path(built["app"]).resolve()
        products = derived / "Build" / "Products" / "Debug-iphonesimulator"
        if not app.is_relative_to(products) or app.suffix != ".app" or not app.is_dir():
            raise SmokeFailure("build_product", "Expected a local Debug Simulator build product", 4)
        bundle = built["bundleId"]
        bridge = work / "AppLoopUI.dylib"
        if driver == "xcuitest":
            env, dylibs = {}, []
        else:
            _build_bridge(bridge, cancelled)
            env = {"APPLOOP_TARGET_BUNDLE": bundle, "APPLOOP_UI": "1"}
            dylibs = [bridge]
        event("booting")
        simulator = device.Device(work, cancelled)
        with simulator, ExitStack() as drivers, ExitStack() as runtime:
            report["provenance"] = provenance.measure(project, app, simulator, before, variant, cancelled)
            _check_cancelled(cancelled)
            event("installing")
            documents = simulator.install(app, bundle)
            report["inputs"]["bundleId"] = bundle
            identity = SmokeIdentity(project, bundle) if steps else None
            if identity is not None:
                runtime.callback(identity.close)
            if any(action == "coldRestart" for action, _ in steps):
                original_container = documents.parent.resolve(strict=True)
                original_identity = original_container.stat()

            endpoint = None
            if any(action == "testEndpoint" for action, _ in steps):
                endpoint = drivers.enter_context(Endpoint())
                env["APPLOOP_TEST_PORT"] = str(endpoint.port)
                env["APPLOOP_TEST_ENDPOINT"] = f"http://127.0.0.1:{endpoint.port}/"
                report["inputs"]["networkScope"] = "test-endpoint-only"

            def start_launch(previous_pid=None):
                launched = time.time()
                runtime_env = identity.start() if identity is not None else {}
                pid = simulator.launch(bundle, {**env, **runtime_env}, dylibs)
                if type(pid) is not int or pid <= 1:
                    raise SmokeFailure("target_pid_changed", "Could not verify the launched app process", 4)
                if pid == previous_pid:
                    raise SmokeFailure("target_pid_changed", "The app launch returned the previous process ID", 4)
                if identity is not None:
                    identity.bind(pid)
                return Launch(app, bundle, simulator.udid, launched, pid)

            event("launching")
            launch = start_launch()
            guarded = launch.guard(cancelled, lambda: step)
            if identity is not None:
                runtime.callback(lambda: report["testIdentity"].update(after=identity.sample(guarded)))
            _check_cancelled(guarded)
            drivers.callback(lambda: _check_cancelled(guarded))

            def use_xcuitest():
                _check_cancelled(guarded)
                event("attaching_xcuitest")
                session = drivers.enter_context(XCUISession(simulator.udid, bundle, work, guarded))
                _check_cancelled(guarded)
                report["inputs"]["driver"] = "xcuitest"
                return XCTestUI(session, guarded)

            if driver == "xcuitest":
                ui = use_xcuitest()
            else:
                ui = UI(documents, guarded)
                report["inputs"]["driver"] = "in-process"
            event("waiting_for_ui")
            try:
                ready = ui.wait(lambda visible: True, stop_if_empty=fallback)
            except SmokeFailure:
                if not fallback:
                    raise
                ready = False
            if not ready:
                ui = use_xcuitest()
                ui.wait(lambda visible: True)
            _check_cancelled(guarded)
            record_assertion("foreground UI", True, "Received a foreground app snapshot")
            if identity is not None:
                report["testIdentity"]["before"] = identity.sample(guarded)
                _check_cancelled(guarded)
            for step, (action, operand) in enumerate(steps, 1):
                event(action)
                arguments = {}
                target = operand
                if action in INPUT_ACTIONS:
                    target = operand["target"]
                    arg = INPUT_ACTIONS[action]
                    arguments[arg] = operand[arg]

                if action == "testEndpoint":
                    passed = endpoint.transition(ui, operand == "online")
                    record_assertion(f"step {step} {action}", passed, "Loopback TCP observation",
                                     details={"scope": "test-endpoint-only", "expected": operand,
                                              "observations": list(endpoint.observations), "confirmed": passed})
                    if not passed:
                        fail("endpoint_unverified", "Could not verify endpoint transition", 4)
                        break
                    continue
                if action == "coldRestart":
                    _check_cancelled(guarded)
                    previous_pid = launch.pid
                    if identity is not None:
                        identity.close()
                    simulator.terminate(bundle, strict=True)
                    guarded = cancelled
                    _wait_for_exit(previous_pid, cancelled)
                    container = simulator.data_container(bundle).resolve()
                    if container != original_container or not os.path.samestat(original_identity, container.stat()):
                        raise SmokeFailure("restart_container_changed", "The app data container changed", 4)

                    # A new bridge process would execute the last command again.
                    (documents / "apploop-ui.in").unlink(missing_ok=True)
                    (documents / "apploop-ui.out").unlink(missing_ok=True)
                    launch = start_launch(previous_pid)
                    guarded = launch.guard(cancelled, lambda: step)
                    ui = UI(documents, guarded)
                    ui.wait(lambda visible: True)
                    _check_cancelled(guarded)
                    if endpoint is not None and not endpoint.observed(ui):
                        raise SmokeFailure("endpoint_unverified", "Endpoint state changed during restart", 4)
                    record_assertion(f"step {step} {action}", True, "Received UI from a new app process",
                                     details={"previousProcessExited": True, "distinctProcess": True,
                                              "sameDataContainer": True})
                    if identity is not None:
                        sample = identity.sample(guarded)
                        report["testIdentity"]["restarts"].append({"step": step, "identity": sample})
                        _check_cancelled(guarded)
                    continue

                if action in LAYOUT_CHECKS:
                    details = ui.check(action, target)
                    _check_cancelled(guarded)
                    passed = details["status"] == "passed"
                    _, message = CHECK_REASONS[action][details["reason"]]
                    record_assertion(f"step {step} {action}", passed, message, details=details)
                    if not passed:
                        fail("ui_assertion", message, 1)
                        break
                    continue

                def condition(visible):
                    if action == "absent":
                        # An empty tree with no previous evidence cannot verify absence.
                        return bool(ui.seen) and target not in visible
                    return target in visible

                if isinstance(ui, XCTestUI) or not fallback:
                    passed = ui.wait(condition)
                else:
                    try:
                        passed = ui.wait(condition) if action != "absent" or target in ui.seen else False
                    except SmokeFailure:
                        passed = False
                    if not passed:
                        ui = use_xcuitest()
                        passed = ui.wait(condition)
                _check_cancelled(guarded)
                if passed and (action == "tap" or action in INPUT_ACTIONS):
                    result = ui.request(time.monotonic() + TIMEOUT, action, target, **arguments)
                    _check_cancelled(guarded)
                    if result is None or result.get("ready") is False:
                        operation = "tap" if action == "tap" else "UI action"
                        raise SmokeFailure("ui_unavailable", f"The app did not acknowledge the {operation}", 4)
                    passed = result["ok"]
                message = "UI check passed" if passed else "Configured UI condition was not met"
                record_assertion(f"step {step} {action}", passed, message)
                if not passed:
                    fail("ui_assertion", message, 1)
                    break
            if allow_screenshot:
                event("screenshot")
                capture = work / "smoke.png"
                screen_before = identity.cursor() if identity else None
                simulator.screenshot(capture)
                if screen_before and identity.cursor() == screen_before and capture.stat().st_size <= 16 << 20:
                    report["screenProof"] = {**screen_before, "digest": sha256(capture.read_bytes()).hexdigest()}
                artifacts.mkdir(exist_ok=True)
                capture.replace(artifacts / capture.name)
        _check_cancelled(cancelled)
    except ProcessGone as exc:
        event("diagnose_exit")
        try:
            _check_cancelled(cancelled)
            details = launch.diagnose(cancelled, ended=exc.ended)
            fail(details["code"], details["message"], 4)
            if "crash" in details:
                report["failure"]["crash"] = details["crash"]
        except InterruptedError:
            fail("CANCELLED", "Smoke run cancelled", 5)
    except InterruptedError:
        fail("CANCELLED", "Smoke run cancelled", 5)
    except FileNotFoundError:
        fail("capability_missing", "A required Xcode tool or iOS UI provider is unavailable", 3)
    except SmokeFailure as exc:
        fail(exc.code, str(exc), exc.exit_code)
    except XCUIError:
        fail("ui_unavailable", "The XCTest UI driver could not start or attach", 4)
    except device.DeviceError as exc:
        if str(exc).startswith("no available iOS Simulator runtime"):
            fail("runtime_missing", "No iOS Simulator runtime is available", 3)
        else:
            fail("smoke_execution", "Simulator operation failed during " + events[-1]["phase"], 4)
    except (OSError, ValueError, subprocess.SubprocessError):
        phase = events[-1]["phase"] if events else "configuration"
        fail("smoke_execution", "iOS smoke execution failed during " + phase, 4)
    finally:
        try:
            if derived.is_symlink():
                derived.unlink()
            elif derived.exists():
                shutil.rmtree(derived)
        except OSError:
            report["cleanup"] = "failed"
            report["cleanupFailure"] = "Could not remove smoke DerivedData"
            if report["exitCode"] == 0:
                fail("build_cleanup", report["cleanupFailure"], 4)
    if simulator is not None and simulator.cleanup != "complete":
        report["cleanup"] = "failed"
        report["cleanupFailure"] = "Could not delete the disposable simulator"
        if report["failure"] is None:
            fail("simulator_cleanup", report["cleanupFailure"], 4)
        report["exitCode"] = 4
    event(report["outcome"])
    if report["failure"]:
        # A bare "code" in a timeline may be a private login code.
        events[-1]["failureCode"] = report["failure"]["code"]
    if report["outcome"] in ("passed", "failed") and "bundleId" in report["inputs"]:
        events[-1]["evidence"] = timeline_evidence(report)
    try:
        timeline = artifacts / "timeline.jsonl"
        reports.write_events(timeline, events)
        report["timelineDigest"] = sha256(timeline.read_bytes()).hexdigest()
    except OSError:
        if report["exitCode"] == 0:
            fail("timeline_write", "Could not write the smoke timeline", 4)
    report["finishedAt"] = time.time_ns() // 1_000_000
    return report

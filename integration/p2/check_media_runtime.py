#!/usr/bin/env python3
"""Verify concurrent synthetic media and RuntimeKit on one disposable iPad."""

import argparse
import json
from pathlib import Path
import re
import signal
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
TERMINAL_STATES = {"stopped", "error"}


class CheckError(RuntimeError):
    pass


class UncertainReply(CheckError):
    pass


def require(condition, message):
    if not condition:
        raise CheckError(message)


def error_code(reply):
    code = reply.get("error", {}).get("code")
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z_0-9]{0,63}", code) else "UNKNOWN"


def make_client(executable):
    def cli(action, *args):
        command = [executable, "--project", ROOT, "--json", "session", action, *args]
        try:
            result = subprocess.run(command, capture_output=True, timeout=15, check=False)
            reply = json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            raise UncertainReply(f"session {action} did not return within 15 seconds") from None
        except ValueError:
            raise UncertainReply(f"session {action} returned invalid JSON") from None
        except OSError:
            raise CheckError("Could not execute apploop") from None
        if not isinstance(reply, dict):
            raise UncertainReply(f"session {action} returned an unexpected reply")
        if result.returncode or reply.get("ok") is not True:
            raise CheckError(f"session {action} failed ({error_code(reply)})")
        return reply

    return cli


def wait_status(cli, sid, ready, label, timeout, *, cleanup=False):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = cli("status", sid)["session"]
        if not cleanup:
            require(row["state"] not in TERMINAL_STATES | {"stopping"},
                    f"Session ended while waiting for {label} ({error_code(row)})")
            if row["media"].get("error"):
                raise CheckError(f"Media relay failed ({error_code(row['media'])})")
        if ready(row):
            return row
        time.sleep(0.25)
    raise CheckError(f"Timed out waiting for {label}")


def counters(row):
    return {
        "videoFrames": row.get("lab", {}).get("videoFrames", 0),
        "audioPackets": row.get("lab", {}).get("audioPackets", 0),
        "videoDelivered": row["media"]["videoDelivered"],
        "audioDelivered": row["media"]["audioDelivered"],
    }


def delivering(row):
    media = row["media"]
    return (media["active"] is True and media["camera"] == media["microphone"] == "synthetic"
            and media.get("videoLayer") == "AVCaptureVideoDataOutputDelegate"
            and media.get("audioLayer") == "AVCaptureAudioDataOutputDelegate")


def fresh(row):
    return row.get("connected") is True and row.get("freshness") == "fresh"


def check(cli, sid):
    wait_status(cli, sid, lambda row: row["state"] == "running", "Input Lab startup", 420)
    wait_status(cli, sid, lambda row: fresh(row.get("runtimeStream", {})), "RuntimeKit connection", 15)
    live = wait_status(cli, sid, lambda row: delivering(row) and min(counters(row).values()) >= 5,
                       "both app media delegates", 15)
    generation = live["media"]["generation"]
    before = cli("stream", sid, "snapshot")
    require(fresh(before) and before.get("processInstance") and before.get("seq", 0) > 0
            and before["snapshot"].get("route") == "home",
            "Expected a fresh RuntimeKit snapshot on the home route")

    action = cli("runtime", sid, "perform", "--request-id", uuid.uuid4().hex,
                 "--params", json.dumps({"name": "route", "args": {"route": "settings"}}))
    require(action.get("transport") == "stream" and action.get("layer") == "runtime-kit",
            "Route action did not use the RuntimeKit stream")
    update = cli("stream", sid, "wait", "--after", str(before["seq"]),
                 "--process-instance", before["processInstance"], "--where", '{"route":"settings"}',
                 "--timeout-ms", "5000")
    require(fresh(update) and update.get("matched") is True and update.get("gap") is False
            and update.get("processInstance") == before["processInstance"]
            and before["seq"] < update.get("matchSeq", 0) <= update["seq"],
            "RuntimeKit did not publish a fresh settings update on the original process without a gap")

    # Sample after the route has changed so pre-action traffic cannot satisfy advancement.
    baseline = counters(cli("status", sid)["session"])
    after = wait_status(cli, sid,
                        lambda row: delivering(row) and row["media"]["generation"] == generation
                        and all(value >= baseline[key] + 3 for key, value in counters(row).items()),
                        "both media delegates to advance after the route change", 12)
    snapshot = cli("stream", sid, "snapshot")
    require(fresh(snapshot) and snapshot.get("processInstance") == before["processInstance"]
            and snapshot["seq"] >= update["matchSeq"] and snapshot["snapshot"].get("route") == "settings",
            "Settings was not current after both media delegates advanced")

    cli("source", sid, "--camera", "off", "--microphone", "off")
    wait_status(cli, sid, lambda row: row["media"]["active"] is False
                and row["media"]["camera"] == row["media"]["microphone"] == "off"
                and row["media"]["generation"] > generation, "both media sources to turn off", 8)
    return {"model": "ipad", "route": "settings", "beforeSeq": before["seq"], "settingsSeq": update["matchSeq"],
            "afterRoute": baseline, "advanced": counters(after), "sourcesOff": True}


def run(cli):
    identity = uuid.uuid4().hex
    name = f"Media and RuntimeKit check {identity}"
    args = ("--demo", "--model", "ipad", "--name", name, "--request-id", identity, "--ttl", "600",
            "--camera", "synthetic", "--microphone", "synthetic", "--duration", "75")
    sid = None
    try:
        try:
            started = cli("start", *args)
        except UncertainReply:
            started = cli("start", *args)
        sid = started["session"]["id"]
        evidence = check(cli, sid)
    finally:
        if sid is None:
            # Recover only this run's session if its start reply was interrupted.
            sid = next((row["id"] for row in cli("list")["sessions"] if row["name"] == name), None)
        if sid is not None:
            try:
                cli("stop", sid)
            except UncertainReply:
                cli("stop", sid)
            stopped = wait_status(cli, sid, lambda row: row["state"] in TERMINAL_STATES,
                                  "session cleanup", 90, cleanup=True)
            require(stopped["cleanup"] == "complete", "Session cleanup incomplete")
    require(stopped["state"] == "stopped", f"Session ended with an error ({error_code(stopped)})")
    return {**evidence, "cleanup": "complete", "outcome": "passed"}


def interrupt(_number, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apploop", type=Path, default=ROOT / "bin" / "apploop",
                        help="Absolute launcher path (default: bin/apploop in this tree)")
    args = parser.parse_args()
    if not args.apploop.is_absolute():
        parser.error("--apploop requires an absolute path")
    signal.signal(signal.SIGTERM, interrupt)
    try:
        result = run(make_client(args.apploop))
    except KeyboardInterrupt:
        print(json.dumps({"outcome": "error", "reason": "Interrupted"}))
        return 130
    except CheckError as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
        return 1
    except (KeyError, TypeError, AttributeError):
        print(json.dumps({"outcome": "error", "reason": "Unexpected apploop response schema"}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

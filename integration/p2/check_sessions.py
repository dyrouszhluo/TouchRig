#!/usr/bin/env python3
"""Exercise two dedicated simulators with synthetic media and PencilKit only.

This check builds the bundled lab, validates live app-window JPEGs in memory,
and always requests cleanup of both leases. It never requests physical input.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop.sessions import call, preview


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def request(op, sid=None, **args):
    if sid is not None:
        args["sessionId"] = sid
    if op in {"start", "pencil", "tap", "source"}:
        args.setdefault("requestId", uuid.uuid4().hex)
    result = call(ROOT, op, args)
    if not result.get("ok"):
        raise RuntimeError(f'{op} rejected: {result["error"]["code"]}')
    return result


def status(sid):
    return request("status", sid)["session"]


def until(sid, condition, label, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = status(sid)
        if condition(item):
            return item
        require(item["state"] not in {"error", "stopped"}, f"{label} ended at {item['stage']}")
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for {label}")


def check_preview(tool, sid):
    # A decoder is necessary because valid but all-black JPEGs have been observed on iPad.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            jpeg = preview(ROOT, sid)
        except RuntimeError:
            time.sleep(0.2)
            continue
        result = subprocess.run([tool], input=jpeg, capture_output=True, timeout=5)
        if result.returncode == 0:
            return result.stdout.decode().strip()
        time.sleep(0.25)
    raise RuntimeError("An Input Lab app window did not produce a nonblank preview.")


def pencil_check(sid, tool):
    def ink():
        image = preview(ROOT, sid)
        result = subprocess.run([tool, "--ink"], input=image, capture_output=True, timeout=5, check=True)
        return int(result.stdout)

    def pencil(action, **kwargs):
        reply = request("pencil", sid, action=action, **kwargs)["receipt"]
        require(reply.get("canvasFound") and reply.get("nativePencil") is False
                and reply.get("layer") == "pencilkit-document", "unexpected Pencil delivery layer")
        return reply

    template = {"x": 0.1, "y": 0.2, "force": 0.3, "time": 0.0, "altitude": 1, "azimuth": 0.4}
    for phase, active in (("hover", True), ("hoverEnd", False)):
        response = pencil("stroke", points=[dict(template, phase=phase)])
        require(response.get("cursorVisible") is active, "hover tracking failed")
    points = []
    for i in range(33):
        progress = i / 32
        points.append(dict(template, x=0.1 + 0.8 * progress, y=0.5 + 0.28 * math.sin(2 * math.pi * progress),
                           time=i / 60, force=progress, altitude=0.8 + 0.5 * progress, azimuth=2 * progress,
                           phase="down" if not i else "up" if i == 32 else "move"))
    rid = uuid.uuid4().hex
    blank = ink()
    draw = pencil("stroke", points=points, requestId=rid)
    first = ink()
    require(first > blank + 100, "first preview after a stroke still shows an empty canvas")
    require(draw.get("injectedStrokeCount") == draw["strokeCount"] == 1
            and draw["pointCount"] == draw["sdkPosted"] == len(points), "Pencil samples not delivered")
    require(pencil("stroke", points=points, requestId=rid) == draw and pencil("status")["strokeCount"] == 1,
            "retry duplicated a stroke")
    require(pencil("stroke", points=points[:-1] + [dict(points[-1], phase="cancel")])["strokeCount"] == 1,
            "cancel committed a stroke")
    lab = until(sid, lambda item: item["lab"]["strokeCount"] == 1 and item["lab"]["sdkCount"] >= 68,
                "Pencil observer")["lab"]
    require(lab["pointCount"] == len(points) and lab["nativePencilCount"] == 0,
            "app and adapter disagree about Pencil samples")
    measured = {}
    for field, low, high, unit in (("force", 0, 1000, "Permille"),
                                   ("altitude", 800, 1300, "Mrad"),
                                   ("azimuth", 0, 2000, "Mrad")):
        bounds = [lab[field + edge + unit] for edge in ("Min", "Max")]
        # PencilKit can quantize values stored in the stroke representation.
        require(abs(bounds[0] - low) <= 5 and abs(bounds[1] - high) <= 5,
                f"Unexpected {field} range in committed PencilKit stroke: {bounds}")
        measured[field + unit] = bounds
    require(pencil("undo")["strokeCount"] == 0, "undo failed")
    undone = ink()
    require(abs(undone - blank) < 100, "first preview after undo still shows ink")
    pencil("stroke", points=points)
    require(pencil("clear")["strokeCount"] == 0, "clear failed")
    cleared = ink()
    require(abs(cleared - blank) < 100, "first preview after clear still shows ink")
    pencil("stroke", points=points)
    visible = request("snapshot", sid)["receipt"]["visible"]
    require("clearDrawing" in visible and "pencilCanvas" in visible, "missing UIKit identifiers")
    require(request("tap", sid, target="clearDrawing")["receipt"]["activated"], "button not activated")
    require(pencil("status")["strokeCount"] == 0, "clear button did not mutate document")
    reset = until(sid, lambda item: not item["lab"]["strokeCount"], "empty drawing")["lab"]
    require(all(value == 0 for key, value in reset.items() if key.endswith(("Permille", "Mrad"))),
            "stale pressure or angle range after clearing drawing")
    return {**measured, "layer": draw["layer"], "points": lab["pointCount"], "nativeTouches": lab["nativePencilCount"],
            "sdkEventsAtCancel": lab["sdkCount"], "hover": True, "cancel": True, "retry": True,
            "inkPixels": {"blank": blank, "first": first, "afterUndo": undone, "afterClear": cleared},
            "undo": True, "clear": True, "uiTap": True}


def summarize(item):
    media, lab = item["media"], item["lab"]
    require(not media.get("error"), "media stream failed")
    for kind, packets, delivered, dropped in (
            ("camera", "videoFrames", "videoDelivered", "videoDropped"),
            ("microphone", "audioPackets", "audioDelivered", "audioDropped")):
        if media[kind] == "off":
            require(media[packets] == media[delivered] == lab[packets] == 0,
                    "a track appeared in the wrong session")
        else:
            require(lab[packets] == media[delivered] >= 5 and media[packets] == media[delivered] + media[dropped],
                    "delegate and relay packet counts disagree")
    return {key: media[key] for key in ("camera", "microphone", "videoFrames", "videoDelivered",
                                         "videoDropped", "audioPackets", "audioDelivered", "audioDropped")}


def stop_all(ids):
    for sid in ids:
        request("stop", sid)
    for sid in ids:
        item = until(sid, lambda row: row["state"] in {"stopped", "error"}, "cleanup", 120)
        require(item["cleanup"] == "complete", "session cleanup incomplete")
        require(request("stop", sid)["session"]["cleanup"] == "complete", "repeated stop failed")


def run():
    ids = []
    report = {}
    with tempfile.TemporaryDirectory(prefix="apploop-window-") as scratch:
        tool = Path(scratch) / "verify-window"
        subprocess.run(["xcrun", "swiftc", Path(__file__).with_name("check_preview.swift"), "-o", tool],
                       check=True, timeout=90)
        try:
            for model in ("iphone", "ipad"):
                args = dict(requestId=uuid.uuid4().hex, name="Check " + model, demo=True, model=model,
                            allowPreview=True, ttl=720)
                sid = request("start", **args)["session"]["id"]
                ids.append(sid)
                require(request("start", **args)["session"]["id"] == sid, "start duplicated a session")
            for sid in ids:
                until(sid, lambda item: item["state"] == "running" and item["media"]["videoReady"]
                      and item["media"]["audioReady"] and item.get("pencil", {}).get("canvasRect")
                      and "lab" in item, "Input Lab startup", 420)
            phone, pad = ids
            report["windows"] = {"iphone": check_preview(tool, phone), "ipad": check_preview(tool, pad)}
            # Only synthesize locally. Hardware guard behavior is covered offline.
            request("source", phone, camera="synthetic", microphone="off", fps=12, seed=27, duration=6)
            request("source", pad, camera="off", microphone="synthetic", tone=740, duration=6)
            for sid, field in ((phone, "videoFrames"), (pad, "audioPackets")):
                until(sid, lambda item: item["media"]["active"] and item["lab"][field] > 3, "live input")
            report["pencil"] = pencil_check(pad, tool)
            require(status(phone)["lab"]["strokeCount"] == 0, "stroke appeared on the other device")
            for sid in ids:
                item = until(sid, lambda row: not row["media"]["active"]
                             and (row["media"]["videoDelivered"] == row["lab"]["videoFrames"])
                             and (row["media"]["audioDelivered"] == row["lab"]["audioPackets"]), "drain")
                report[item["model"]] = summarize(item)
            generation = status(phone)["media"]["generation"]
            request("source", phone, camera="off", microphone="synthetic", duration=60, tone=650)
            fresh = until(phone, lambda row: row["lab"]["audioPackets"] > 10, "track switch")
            require(fresh["media"]["generation"] > generation and fresh["media"]["videoDelivered"] == 0,
                    "stale counters after switching sources")
            stop_all([pad])
            after = status(phone)
            require(after["state"] == "running" and after["lab"]["audioPackets"] > fresh["lab"]["audioPackets"],
                    "stopping iPad interrupted iPhone")
            request("source", phone, camera="off", microphone="off")
            require(not status(phone)["media"]["active"], "off did not stop input")
            events = request("events", phone)["events"]
            require(events and not request("events", phone, after=events[-1]["seq"])["events"],
                    "event cursor did not advance")
            report.update(isolation=True, sourceSwitch=True, eventCursor=True)
        finally:
            stop_all(ids)
    return {**report, "cleanup": "complete", "outcome": "passed"}


if __name__ == "__main__":
    try:
        print(json.dumps(run(), indent=2))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"outcome": "error", "reason": str(error)}))
        sys.exit(1)

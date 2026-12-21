"""Freeze app pixels and hierarchy together. Correlate nearby, separately sampled SDK state."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from .extension_api import Fault
from .session_protocol import SessionError, finite, invalid, lease, open_private, private_directory


def _identity(home, alias):
    """Compare registered test identities locally without including the alias on a card."""
    folder = private_directory(home / "reviews", create=True)
    with lease(folder / ".identity-lock"):
        with os.fdopen(open_private(folder / ".identity", os.O_RDWR | os.O_CREAT), "r+b") as data:
            key = data.read(33)
            if not key:
                key = secrets.token_bytes(32)
                data.write(key)
                data.flush()
                os.fsync(data.fileno())
            if len(key) != 32:
                raise Fault("REVIEW_UNAVAILABLE", "The local comparison key is unavailable.", 3)
    return hmac.digest(key, alias.encode("utf-8"), "sha256").hex()


def context(home, first, last, timeline, debugger=None):
    """Do not imply a single atomic transaction across UI and RuntimeKit streams."""
    from .timeline import _state
    runtime = {key: last[key] for key in ("state", "freshness", "ageMs", "staleReason", "seq", "processInstance",
                                        "gap", "connected") if key in last}
    snapshot = last.get("snapshot")
    if isinstance(snapshot, dict):
        fields = _state(snapshot)
        runtime.update(**fields)
        runtime["route"] = fields["route"]["id"]
        alias = snapshot.get("login", {}).get("alias")
        if runtime["login"]["status"] == "signed-in" and isinstance(alias, str) and alias:
            runtime["accountProof"] = _identity(home, alias)
    runtime["aligned"] = bool(first.get("processInstance")
                              and first["processInstance"] == last.get("processInstance")
                              and first.get("seq") == last.get("seq")
                              and first.get("freshness") == last.get("freshness") == "fresh")
    if not runtime.get("state"):
        runtime.update(state="unavailable", freshness="unknown")
    return {"runtime": runtime, "timeline": timeline, "debugger": debugger or {"state": "unavailable"}}


def _coords(args):
    op = args.get("operation")
    if op not in ("tapPoint", "swipe"):
        raise invalid("operation")
    required = {"x", "y"} if op == "tapPoint" else {"x", "y", "endX", "endY"}
    if required != (args.keys() & {"x", "y", "endX", "endY"}) or any(
            not finite(args[k]) or not 0 <= args[k] <= 1 for k in required):
        raise invalid("coordinates")
    if op == "swipe" and (args["x"], args["y"]) == (args["endX"], args["endY"]):
        raise invalid("swipe")
    return {k: args[k] for k in required}


def ios_worker(worker, action, args):
    """Called only via the existing session capability on the worker's serial input loop."""
    from .sessions import _ready
    from .session_protocol import ok
    public = worker.current()["session"]
    if type(args) is not dict or worker.session_id != args.get("sessionId"):
        raise invalid("sessionId")
    _ready(public, "preview")
    if worker.preview is None or args.get("allowPreview") is not True:
        raise SessionError("PREVIEW_FORBIDDEN", "This operation requires consent for app preview.", 3)
    worker.check_app()
    worker.debugger.require_running()
    worker.device.verify_ownership()
    if action == "_review_gesture":
        fields = _coords(args)
        op = args["operation"]
        identity = worker.timeline.begin(op, fields)
        try:
            worker.bridge("ui", op, fields)
        except SessionError as exc:
            worker.timeline.finish(identity, ok=False, code=exc.code)
            raise
        worker.timeline.finish(identity, ok=True)
        return ok(activated=True, platform="ios", operation=op, actionId=identity)
    worker.wait_for_ink()
    from .provenance import tree_digest
    workspace = tree_digest(worker.store.project, source=True, cancelled=worker.cancelled) if not public["demo"] else None
    before = worker.stream.status()
    try:
        frame = worker.preview.freeze(worker.cancelled)
    except RuntimeError:
        raise SessionError("REVIEW_FRAME_UNAVAILABLE", "The foreground app could not provide a protected frame.", 3)
    after = worker._connection(worker.stream.snapshot())
    if workspace and workspace != tree_digest(worker.store.project, source=True, cancelled=worker.cancelled):
        workspace = None
    _ready(worker.current()["session"], "preview")
    device = {k: public[k] for k in ("deviceKey", "model", "bundleId", "app", "demo") if k in public}
    device.update(platform="ios", sessionId=worker.session_id)
    evidence = worker.timeline.review()
    details = context(worker.store.root.parent, before, after, evidence, worker.debugger.status())
    return ok(frame={**frame, "platform": "ios", "device": device, "step": evidence.get("step"),
                     "build": public.get("provenance", {}), "context": details, "captureSourceDigest": workspace})


def _ios(project, action, args):
    from .sessions import Store, _contact, _ready
    store = Store(project)
    with store.lock():
        folder, state = store.load(args["sessionId"])
        _ready(state["session"], "preview")
    result = _contact(folder, "_" + action, {**args, "allowPreview": True})
    if result.get("error"):
        error = result["error"]
        raise Fault(error["code"], error["message"], result["exitCode"])
    return result


def _android_debugger(before, after, owner_pid):
    if "observed" in (before.get("debuggerSample"), after.get("debuggerSample")):
        return {"state": "observed", "used": True, "source": "androidProcessSampling"}
    if (type(owner_pid) is int and before.get("debuggerPid") == after.get("debuggerPid") == owner_pid
            and before.get("processInstance") and before["processInstance"] == after.get("processInstance")
            and all(sample.get("freshness") == "fresh" and sample.get("connected") is True
                    and sample.get("debuggerSample") == "detached" for sample in (before, after))):
        return {"state": "detached", "used": False, "nativeCommandUsed": False,
                "source": "androidProcessSampling"}
    return {"state": "unavailable"}


def _android(home, action, args):
    from . import android_frame
    from .android import _target
    from .android_emulator import Leases
    from .android_stream import _contact, _directory
    from .trace_tools import target_trace
    leases = Leases(home)
    with _target(leases, args) as serial:
        lease_id = args["leaseId"]
        package = args.get("package") or android_frame._window(serial, None).package
        target = home, serial, package, lease_id
        if action == "review_gesture":
            fields = _coords(args)
            trace = target_trace(*target, "trace_begin", action=args["operation"], **fields)
            try:
                result = android_frame.gesture(serial, package, args)
            except Fault as error:
                if "actionId" in trace:
                    target_trace(*target, "trace_finish", actionId=trace["actionId"], ok=False, code=error.code)
                raise
            if "actionId" in trace:
                target_trace(*target, "trace_finish", actionId=trace["actionId"], ok=True)
                result["actionId"] = trace["actionId"]
            return result

        def read(name, params):
            folder = _directory(*target)
            try:
                if (folder / ".endpoint").is_file():
                    return _contact(private_directory(folder), name, params)
            except (OSError, Fault, SessionError):
                pass
            return {}

        def review_state(snapshot):
            return read("review_state", {"snapshot": snapshot}) or read(
                "read", {"operation": "snapshot" if snapshot else "status"})

        before = review_state(False)
        frame = android_frame.freeze(serial, package, include_owner_pid=True)
        after = review_state(True)
        evidence = read("review_timeline", {}) or {"gap": True, "events": []}
        evidence.pop("expiresAt", None)
        device = {"platform": "android", "serial": serial, "package": package, "leaseId": lease_id,
                  "model": leases._load(lease_id).get("avd")}
        debugger = _android_debugger(before, after, frame.pop("ownerPid", None))
        frame.update(device=device, context=context(home, before, after, evidence, debugger), step=evidence.get("step"))
        return {"frame": frame}


def dispatch(project, home, action, args):
    if action == "review_gesture":
        _coords(args)
    elif action != "review_freeze" or args.get("allowPreview") is not True:
        raise Fault("PREVIEW_FORBIDDEN", "Confirm one local review frame before capturing it.", 3)
    if "sessionId" in args and not {"serial", "leaseId", "package"} & args.keys():
        return _ios(project, action, args)
    if "sessionId" not in args and {"serial", "leaseId"} <= args.keys():
        return _android(home, action, args)
    raise invalid("target")


def freeze(project, home, args, store, *, studio=False):
    raw = dispatch(project, home, "review_freeze", args)["frame"]
    data = raw.pop("data")
    image = base64.b64decode(data, validate=True)
    nodes = raw["nodes"]
    # Visible labels are ephemeral even for a saved card. Editable pixels are
    # masked by the native provider or the entire frame is refused.
    raw["nodes"] = [{k: v for k, v in row.items() if k != "label"} for row in nodes]
    fid = store.put_frame(raw, image)
    return {"frame": {k: v for k, v in raw.items() if k != "context"} |
            {"data": data, "nodes": nodes if studio else raw["nodes"], "frameId": fid}}

"""One local reporter queue. Agents can request recheck, never confirm work."""

from hashlib import sha256
import time

from . import provenance, review_conditions, review_geometry, review_proof
from .extension_api import Fault
from .session_protocol import invalid


def _conflict():
    raise Fault("REVIEW_CONFLICT", "The issue or its revision changed. Read the card before acting.", 3)


def _unconfirmed(reason):
    return {"eligible": False, "reason": reason}


def _source(project):
    return provenance.tree_digest(project, source=True, cancelled=lambda: False)


def _event(event, state, *, reason=None, note=None):
    row = {"at": time.time_ns() // 1_000_000, "state": state, "event": event}
    if reason:
        row["reason"] = reason
    if note:
        row["note"] = note
    return row


def _baseline(project, card, args):
    selected = card.get("scenario")
    if card.get("baseline"):
        _conflict()
    if "scenario" in args:
        if selected and selected["name"] != args["scenario"]:
            return {}, _unconfirmed("SCENARIO_CHANGED")
        selected = selected or review_proof.describe(project, args["scenario"])
    if not selected:
        return {}, _unconfirmed("SCENARIO_REQUIRED")
    result = review_proof.baseline(project, dict(card, scenario=selected), args["runId"])
    if result["eligible"]:
        return {"scenario": selected, "baseline": result}, result
    return {}, result


def _check(project, store, card, args):
    fid, run_id = args.get("frameId"), args.get("runId")
    if args.get("allowPreview") is not True:
        return _unconfirmed("FRAME_REQUIRED"), None, None
    # A missing image may be supplied later for the same fresh run. Reopening
    # the issue invalidates the old round without deleting its artifacts.
    round_start = max((row["at"] for row in card["history"] if row["event"] in ("claimed", "reopened")),
                      default=card["createdAt"])
    reason = review_conditions.original_problem(card)
    if reason:
        return _unconfirmed(reason), None, None
    result = {}
    if card.get("scenario"):
        if not card.get("baseline"):
            return _unconfirmed("BASELINE_REQUIRED"), None, None
        if not run_id:
            return _unconfirmed("RUN_REQUIRED"), None, None
        if any(item.get("runId") == run_id and item.get("eligible") for item in card.get("attempts", [])):
            return _unconfirmed("STALE_RUN"), None, None
        result, image = review_proof.linked(project, card, run_id, with_image=not fid)
        if not result["eligible"]:
            return result, None, None
        if result["startedAt"] <= round_start:
            return _unconfirmed("STALE_RUN"), None, None
        if image is not None:
            result["source"] = "scenario"
            return result, image, None
    elif run_id:
        return _unconfirmed("SCENARIO_REQUIRED"), None, None

    if not fid:
        return _unconfirmed("FRAME_REQUIRED"), None, None
    try:
        frame, image = store.frame(fid)
    except Fault as error:
        if error.code == "FRAME_NOT_FOUND":
            return _unconfirmed("FRAME_REQUIRED"), None, None
        raise
    if not round_start < frame.get("capturedAt", 0) <= time.time_ns() // 1_000_000:
        return _unconfirmed("INVALID_CAPTURE_TIME"), None, None
    source = _source(project) if card["device"]["platform"] == "ios" else None
    checked = review_conditions.compare(card, frame, source_digest=source, scenario=bool(result))
    if not checked["eligible"]:
        return checked, None, None
    runtime = frame["context"]["runtime"]
    if result:
        if frame["build"]["sourceDigest"] != result["build"]["sourceDigest"]:
            return _unconfirmed("STALE_SOURCE"), None, None
        if not runtime.get("route") or runtime["route"] != card["context"]["runtime"].get("route"):
            return _unconfirmed("ROUTE_CHANGED"), None, None
        result["scenarioBuild"] = result["build"]
    else:
        result = checked
        result["step"] = frame["step"]
    # Keep no free text labels, credentials or raw screenshot in the metadata.
    result.update(source="frame", build=frame["build"], device=frame["device"], capturedAt=frame["capturedAt"],
                  runtime={key: runtime[key] for key in ("route", "login", "seq", "storage", "freshness")
                           if key in runtime}, timelineCursor=frame["context"]["timeline"].get("cursor"))
    return result, review_geometry.comparison_image(image), fid


def _revalidate(project, store, card):
    result = card.get("verification") or {}
    if result.get("eligible") is not True or not result.get("imageVariant"):
        return "INCOMPLETE_EVIDENCE"
    for variant, digest in (("original", card["originalDigest"]), ("marked", card["markedDigest"]),
                            (result["imageVariant"], result["imageDigest"])):
        try:
            _, data = store.image(card["cardId"], variant)
        except Fault:
            return "INVALID_ARTIFACT"
        if sha256(data).hexdigest() != digest:
            return "INVALID_ARTIFACT"
    if card.get("scenario"):
        linked, image = review_proof.linked(project, card, result.get("runId"), with_image=result["source"] == "scenario")
        if not linked["eligible"]:
            return linked["reason"]
        if linked["build"] != result.get("scenarioBuild", result["build"]):
            return "STALE_RUN"
        if image is not None and sha256(image).hexdigest() != result["imageDigest"]:
            return "INVALID_ARTIFACT"
    if card["device"]["platform"] == "ios" and _source(project) != result["build"]["sourceDigest"]:
        return "STALE_SOURCE"
    return None


def transition(project, store, card, name, args, *, studio):
    state = card["state"]
    if args["revision"] != card["revision"]:
        _conflict()
    patch, image, consume = {}, None, None
    note = args.get("note", "").strip()
    if name == "review_claim":
        if state != "pending":
            _conflict()
        event = _event("claimed", "working")
        if "assignee" in args:
            patch["assignee"] = args["assignee"]
    elif name == "review_baseline":
        if state not in ("working", "needsEvidence"):
            _conflict()
        patch, result = _baseline(project, card, args)
        event = _event("baseline" if result["eligible"] else "needsEvidence",
                       "working" if result["eligible"] else "needsEvidence", reason=result["reason"])
        event["runId"] = args["runId"]
    elif name == "review_verify":
        if state not in ("working", "needsEvidence"):
            _conflict()
        if not note:
            raise invalid("note")
        result, image, consume = _check(project, store, card, args)
        eligible = result["eligible"]
        event = _event("verified" if eligible else "needsEvidence",
                       "recheck" if eligible else "needsEvidence", reason=result["reason"], note=note)
        if args.get("runId"):
            result["runId"] = event["runId"] = args["runId"]
        result.update(note=note, at=event["at"])
        if image is not None:
            result.update(imageDigest=sha256(image).hexdigest(), imageVariant=f"verification-{card['revision'] + 1}")
        patch.update(verification=result, attempts=[*card.get("attempts", []), result])
    elif name == "review_confirm" and studio:
        if state != "recheck":
            _conflict()
        reason = _revalidate(project, store, card)
        if reason:
            patch["verification"] = dict(card["verification"], eligible=False, reason=reason)
            event = _event("needsEvidence", "needsEvidence", reason=reason)
        else:
            event = _event("confirmed", "confirmed", reason="HUMAN_CONFIRMED", note=note)
    elif name == "review_reopen" and studio:
        if state not in ("needsEvidence", "confirmed", "recheck"):
            _conflict()
        patch.update(assignee=None, verification=None)
        event = _event("reopened", "pending", reason="HUMAN_REOPENED", note=note)
    else:
        raise invalid("operation")
    patch.update(state=event["state"], reason=event.get("reason"), history=[*card["history"], event])
    return store.update(card["cardId"], args["revision"], patch, evidence=image, consume=consume)

"""AppLoop release planning, local approvals, and idempotent distribution."""

import os
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from .delivery_build import build_android, build_ios, sandbox_build
from .delivery_support import (
    DIGEST, adapter_command, clean_commit, decode, encode, environment, fail, file_sha,
    load_profile, locked, read_json, sha, snapshot, write_json,
)
from .extension_api import tool

STAGES = ("sign", "upload", "beta", "publish")
_APPROVAL_TTL = 24 * 60 * 60
_STRING = {"type": "string"}
_ID = {"deliveryId": _STRING}
_STAGE = {"type": "string", "enum": list(STAGES)}
TOOLS = [
    tool("delivery_plan", "Pin a clean repository HEAD and an administrator release profile.",
         {"profile": _STRING, "commit": _STRING}, ("profile", "commit")),
    tool("delivery_verify", "Run the administrator test verifier against the pinned Git snapshot.",
         _ID, ("deliveryId",)),
    tool("delivery_status", "Read release provenance, stage review digests and redacted receipts.",
         _ID, ("deliveryId",)),
    tool("delivery_execute", "Execute an independently approved release stage or reconcile a prior attempt.",
         {**_ID, "stage": _STAGE}, ("deliveryId", "stage")),
]


def _assert_digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        fail("DELIVERY_ID", "Expected a full lowercase delivery digest.", 2)


def _stage(value):
    if value not in STAGES:
        fail("DELIVERY_STAGE", "Unknown release stage.", 2)
    return value


def _state(base, delivery_id):
    _assert_digest(delivery_id)
    folder = base / delivery_id
    try:
        record = read_json(folder / "state.json")
    except FileNotFoundError:
        fail("DELIVERY_NOT_FOUND", "The release plan does not exist.", 3)
    if record.get("deliveryId") != delivery_id:
        fail("DELIVERY_STATE", "The release plan failed identity validation.")
    return folder, record


def _profile(project, state):
    profile = load_profile(project, state["profile"])
    if state["profileDigest"] != profile["fingerprint"]:
        fail("DELIVERY_PROFILE_CHANGED", "Administrator release policy changed. Create a new plan.", 2)
    return profile


def _request(state, stage):
    verification = state.get("verification")
    if not verification:
        return None
    if stage == "sign":
        return {"deliveryId": state["deliveryId"], "stage": stage, "commit": state["commit"],
                "tree": state["tree"], "profileDigest": state["profileDigest"],
                "evidenceSha256": verification["evidenceSha256"]}
    previous = STAGES[STAGES.index(stage) - 1]
    prereq = state["completed"].get(previous)
    signed = state["completed"].get("sign")
    if not (prereq and signed):
        return None
    return {"deliveryId": state["deliveryId"], "stage": stage, "sha256": signed["sha256"],
            "certificateSha256": signed["certificateSha256"], "destination": state["destination"],
            "prerequisite": prereq.get("receiptSha256", signed["sha256"])}


def _digest(state, stage):
    request = _request(state, stage)
    return sha(encode(request)) if request else None


def _approved(state, stage, digest):
    grant = state["approvals"].get(stage)
    if not grant or not digest:
        return False
    return (grant.get("digest") == digest
            and 0 <= time.time() - grant["approvedAt"] < _APPROVAL_TTL)


def _operation_key(state, stage):
    signed = state["completed"]["sign"]
    return sha(encode([state["mode"], state["platform"], state["destination"], state["bundleId"],
                       signed["sha256"], stage]))


def _status(base, state):
    stages = {}
    for stage in STAGES:
        digest = _digest(state, stage)
        completed = state["completed"].get(stage)
        stage_details = {"reviewDigest": digest}
        if completed:
            stage_details.update(status="complete", **completed)
        else:
            if not digest:
                stage_details["status"] = "blocked"
            elif stage != "sign" and (base / "operations" / (_operation_key(state, stage) + ".json")).is_file():
                stage_details["status"] = "reconcile"
            elif _approved(state, stage, digest):
                stage_details["status"] = "approved"
            else:
                stage_details["status"] = "awaiting-approval"
        stages[stage] = stage_details
    return {key: state[key] for key in (
        "deliveryId", "mode", "platform", "commit", "tree", "profile", "profileDigest", "destination", "bundleId",
    )} | {"verification": state.get("verification"), "stages": stages}


def _plan(base, project, commit, profile_name):
    profile = load_profile(project, profile_name)
    tree = clean_commit(project, commit)
    delivery_id = sha(encode([profile_name, profile["fingerprint"], commit, tree]))
    folder = base / delivery_id
    folder.mkdir(mode=0o700, exist_ok=True)
    if not (folder / "state.json").exists():
        write_json(folder / "state.json", {
            "deliveryId": delivery_id, "profile": profile_name, "profileDigest": profile["fingerprint"],
            "commit": commit, "tree": tree, "mode": profile["mode"], "platform": profile["platform"],
            "bundleId": profile["bundleId"], "destination": profile["destination"],
            "approvals": {}, "completed": {},
        })
    return _status(base, _state(base, delivery_id)[1])


def _manifest(state, path):
    write_json(path, {key: state[key] for key in (
        "deliveryId", "commit", "tree", "mode", "platform", "bundleId", "profileDigest",
    )})


def _input(project, state, work):
    if clean_commit(project, state["commit"]) != state["tree"]:
        fail("DELIVERY_SNAPSHOT", "Reviewed Git tree changed.")
    source = work / "source"
    snapshot(project, state["commit"], source)
    manifest = work / "review.json"
    _manifest(state, manifest)
    return source, manifest


def _verified(project, folder, profile, state):
    if state.get("verification"):
        return
    with tempfile.TemporaryDirectory(prefix="verify-", dir=folder) as temp:
        work = Path(temp)
        source, manifest = _input(project, state, work)
        raw = adapter_command(profile, [profile["verifier"], "verify", str(source), str(manifest)],
                              work, "DELIVERY_TEST_FAILED", env=environment(work), limit=65536)
        result = decode(raw, "DELIVERY_TEST_FAILED")
        tests = result.get("tests")
        evidence = result.get("reportSha256")
        if (result.get("outcome") != "passed" or result.get("exitCode") != 0
                or result.get("commit") != state["commit"] or result.get("tree") != state["tree"]
                or type(tests) is not int or not 1 <= tests <= 10000000
                or not isinstance(evidence, str) or not DIGEST.fullmatch(evidence)):
            fail("DELIVERY_TEST_FAILED", "The reviewed snapshot lacks successful, matching test evidence.", 1)
        state["verification"] = {
            "outcome": "passed", "tests": tests, "reportSha256": evidence, "evidenceSha256": sha(raw),
            "verifierSha256": file_sha(Path(profile["verifier"])),
        }
        write_json(folder / "state.json", state)


def _file(folder, completed):
    name = completed.get("artifact")
    if name not in ("release.ipa", "release.aab", "release.apk"):
        fail("DELIVERY_ARTIFACT", "The signed release artifact name is invalid.")
    artifact = folder / name
    if (artifact.is_symlink() or not artifact.is_file()
            or file_sha(artifact) != completed.get("sha256")):
        fail("DELIVERY_ARTIFACT", "The signed release artifact failed its digest check.")
    return artifact


def _sign(project, folder, profile, state):
    with tempfile.TemporaryDirectory(prefix="sign-", dir=folder) as temp:
        work = Path(temp)
        source, manifest = _input(project, state, work)
        env = environment(work)
        if profile["mode"] == "sandbox":
            artifact, fingerprint = sandbox_build(source, work, profile, env, manifest)
        elif profile["platform"] == "ios":
            artifact, fingerprint = build_ios(source, work, profile, env)
        else:
            artifact, fingerprint = build_android(source, work, profile, env)
        name = "release" + artifact.suffix
        digest = file_sha(artifact)
        artifact.chmod(0o400)
        with artifact.open("rb") as signed:
            os.fsync(signed.fileno())
        os.replace(artifact, folder / name)
        state["completed"]["sign"] = {"artifact": name, "sha256": digest, "certificateSha256": fingerprint}
        write_json(folder / "state.json", state)


def _distribution_result(raw, key):
    result = decode(raw, "DELIVERY_RECONCILE")
    if result.get("key") != key:
        fail("DELIVERY_RECONCILE", "The adapter response did not match the operation key.")
    status = result.get("state")
    if status == "succeeded":
        receipt = result.get("receipt")
        if not isinstance(receipt, str) or not receipt or len(receipt) > 4096:
            fail("DELIVERY_RECONCILE", "The adapter did not return a valid success receipt.")
        return {"receiptSha256": sha(receipt.encode("utf-8", "surrogatepass"))}
    if status == "absent":
        return None
    fail("DELIVERY_RECONCILE", "Distribution may still be pending. Retry to reconcile its operation key.", 3)


def _distribute(base, folder, profile, state, stage):
    artifact = _file(folder, state["completed"]["sign"])
    operations = base / "operations"
    operations.mkdir(mode=0o700, exist_ok=True)
    key = _operation_key(state, stage)
    journal = operations / (key + ".json")
    if journal.exists():
        attempt = read_json(journal)
        completed = attempt.get("completed")
        if completed:
            state["completed"][stage] = completed
            write_json(folder / "state.json", state)
            return
    else:
        attempt = None
    request = {**_request(state, stage), "mode": state["mode"], "platform": state["platform"],
               "bundleId": state["bundleId"], "key": key}
    if stage != "upload":
        request["previousKey"] = _operation_key(state, STAGES[STAGES.index(stage) - 1])

    with tempfile.TemporaryDirectory(prefix="distribution-", dir=folder) as temp:
        work = Path(temp)
        manifest = work / "distribution.json"
        write_json(manifest, request)
        args = [profile["distributor"]]
        env = environment(work)
        receipt = None
        if attempt:
            receipt = _distribution_result(adapter_command(
                profile, [*args, "lookup", str(manifest)], work, "DELIVERY_RECONCILE",
                env=env, limit=8192,
            ), key)
        if receipt is None:
            staged = work / artifact.name
            shutil.copyfile(artifact, staged)
            staged.chmod(0o400)
            if file_sha(staged) != request["sha256"]:
                fail("DELIVERY_ARTIFACT", "The staged distribution input failed its digest check.")
            # Persist before calling submit, including when lookup authoritatively returns absent.
            write_json(journal, {"key": key, "attempted": True})
            receipt = _distribution_result(adapter_command(
                profile, [*args, "submit", str(manifest), str(staged)], work,
                "DELIVERY_RECONCILE", env=env, limit=8192,
            ), key)
            if receipt is None:
                fail("DELIVERY_RECONCILE", "Distribution has no confirmed receipt. Retry to reconcile.", 3)
        completed = {"operationKey": key, **receipt}
        write_json(journal, {"key": key, "completed": completed})
        state["completed"][stage] = completed
        write_json(folder / "state.json", state)


def _handle(name, args, project, home):
    with locked(home) as base:
        if name == "delivery_plan":
            return _plan(base, project, args.get("commit"), args.get("profile"))
        folder, state = _state(base, args.get("deliveryId"))
        if name == "delivery_status":
            if "sign" in state["completed"]:
                _file(folder, state["completed"]["sign"])
            return _status(base, state)

        profile = _profile(project, state)
        if name == "delivery_verify":
            _verified(project, folder, profile, state)
        elif name == "delivery_execute":
            stage = _stage(args.get("stage"))
            if stage in state["completed"]:
                _file(folder, state["completed"]["sign"])
            elif not _approved(state, stage, _digest(state, stage)):
                fail("DELIVERY_APPROVAL_REQUIRED", "Approve this exact stage review digest in the local CLI.", 3)
            elif stage == "sign":
                _sign(project, folder, profile, state)
            else:
                _distribute(base, folder, profile, state, stage)
        else:
            fail("DELIVERY_TOOL", "Unknown release operation.", 2)
        return _status(base, state)


def handle(name, args, project, home):
    try:
        return _handle(name, args, project.resolve(), home.resolve())
    except (OSError, tarfile.TarError):
        fail("DELIVERY_IO", "Release inputs or local state could not be read or written.")


def _confirm_terminal(stage, digest, state):
    try:
        flags = os.O_RDWR | os.O_NOCTTY
        with os.fdopen(os.open("/dev/tty", flags), "r+b", buffering=0) as terminal:
            if not os.isatty(terminal.fileno()):
                fail("DELIVERY_TTY", "A local interactive terminal is required for release approval.", 2)
            terminal.write(
                (f"Approve {stage} ({state['mode']}) for {state['bundleId']} → {state['destination']}\n"
                 f"Commit {state['commit']}\nReview digest {digest}\n"
                 "Type the full review digest to approve: ").encode()
            )
            return terminal.readline(128).strip() == digest.encode()
    except OSError:
        fail("DELIVERY_TTY", "A local interactive terminal is required for release approval.", 2)


def local_approve(project, home, delivery_id, stage, digest):
    """Record an explicit local approval. The CLI must call this directly."""
    _assert_digest(digest)
    _stage(stage)
    try:
        with locked(home.resolve()) as base:
            folder, state = _state(base, delivery_id)
            _profile(project.resolve(), state)
            if _digest(state, stage) != digest or stage in state["completed"]:
                fail("DELIVERY_APPROVAL_STALE", "The supplied digest does not match a pending stage.", 2)
            if stage != "sign":
                _file(folder, state["completed"]["sign"])
            if not _confirm_terminal(stage, digest, state):
                fail("DELIVERY_APPROVAL_DECLINED", "The release approval was declined.", 1)
            state["approvals"][stage] = {"digest": digest, "approvedAt": time.time()}
            write_json(folder / "state.json", state)
            return _status(base, state)
    except OSError:
        fail("DELIVERY_IO", "Local release state could not be read or written.")

"""AppLoop release planning, local approvals, and idempotent distribution."""

import os
import secrets
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from . import publish_proof
from .candidate import FAILURE_CODES, REQUIRED_PROOFS, is_digest, valid_manifest
from .delivery_build import build_android, build_ios, sandbox_build
from .delivery_support import (
    DIGEST, LABEL, adapter_command, checked_path, clean_commit, decode, encode, environment, fail, file_sha,
    load_profile, locked, read_json, sha, snapshot, write_json,
)
from .extension_api import Fault, tool

STAGES = ("sign", "upload", "beta", "publish")
_APPROVAL_TTL = 24 * 60 * 60
_STRING = {"type": "string"}
_ID = {"deliveryId": _STRING}
_STAGE = {"type": "string", "enum": list(STAGES)}
TOOLS = [
    tool("delivery_observe", "Read a submitted release's review, market availability, installed smoke and health.",
         _ID, ("deliveryId",)),
    tool("delivery_plan", "Pin a clean repository HEAD and an administrator release profile.",
         {"profile": _STRING, "commit": _STRING}, ("profile", "commit")),
    tool("delivery_verify", "Verify the pinned Git snapshot against the administrator candidate policy.",
         _ID, ("deliveryId",)),
    tool("delivery_verify_publish", "Check independent internal install, upgrade, and store materials evidence.",
         _ID, ("deliveryId",)),
    tool("delivery_status", "Read release provenance, stage review digests and redacted receipts.",
         _ID, ("deliveryId",)),
    tool("delivery_execute", "Execute an approved release stage. Writes after a timeout require explicit retry.",
         {**_ID, "stage": _STAGE, "retry": {"type": "boolean"}}, ("deliveryId", "stage")),
    tool("delivery_reconcile", "Query a prior attempt. Explicit approval is required to open a provider edit.",
         {**_ID, "stage": _STAGE, "allowProviderWrite": {"type": "boolean"}}, ("deliveryId", "stage")),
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


def _request(state, stage, *, review=False, now=None):
    verification = state.get("verification")
    if not verification:
        return None
    if stage == "sign":
        if state["mode"] == "production" and stage not in state["completed"] and not _candidate_current(state):
            return None
        return {"deliveryId": state["deliveryId"], "stage": stage, "commit": state["commit"],
                "tree": state["tree"], "profileDigest": state["profileDigest"],
                "evidenceSha256": verification["evidenceSha256"]}
    previous = STAGES[STAGES.index(stage) - 1]
    prereq = state["completed"].get(previous)
    signed = state["completed"].get("sign")
    if not (prereq and signed):
        return None
    request = {"deliveryId": state["deliveryId"], "stage": stage, "sha256": signed["sha256"],
               "certificateSha256": signed["certificateSha256"], "destination": state["destination"],
               "prerequisite": prereq.get("receiptSha256", signed["sha256"])}
    if review and stage == "publish" and state["mode"] == "production":
        if stage in state["completed"]:
            proof_digest = state["completed"][stage].get("publishProofSha256")
        elif publish_proof.current(state, now=time.time() if now is None else now):
            proof_digest = state["publishProof"]["sha256"]
        else:
            return None
        if not is_digest(proof_digest):
            return None
        request["publishProofSha256"] = proof_digest
    return request


def _digest(state, stage, *, now=None):
    request = _request(state, stage, review=True, now=now)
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
            if stage != "sign" and _request(state, stage) and (journal := _journal(base, state, stage)).is_file():
                attempt = read_json(journal)
                observation = attempt.get("observation", "pending")
                action = {"absent": "execute-retry", "provider-write-required": "reconcile-with-provider-write"}
                stage_details.update(status="reconcile", operationKey=_operation_key(state, stage),
                                     observation=observation, nextAction=action.get(observation, "reconcile"),
                                     approvalCurrent=_approved(state, stage, digest))
            elif not digest:
                stage_details["status"] = "blocked"
            elif _approved(state, stage, digest):
                stage_details["status"] = "approved"
            else:
                stage_details["status"] = "awaiting-approval"
        if stage == "publish" and state["mode"] == "production" and not completed:
            proof = state.get("publishProof")
            stage_details["evidence"] = {"status": "unknown"}
            if digest:
                stage_details["evidence"] = {"status": "verified", "sha256": proof["sha256"],
                                             "expiresAt": proof["proof"]["expiresAt"],
                                             "target": proof["proof"]["target"]}
        stages[stage] = stage_details
    status = {key: state[key] for key in (
        "deliveryId", "mode", "platform", "commit", "tree", "profile", "profileDigest", "destination", "bundleId",
    )} | {"verification": state.get("verification"), "stages": stages}
    if state["mode"] == "production":
        current = _candidate_current(state)
        status.update(releaseEligible=current, verificationFailure=state.get("verificationFailure"))
    return status


def _build_configuration(profile):
    build = {"configuration": "Release"}
    if profile["platform"] == "ios":
        project = checked_path(profile.get("xcodeProject"))
        scheme = profile.get("scheme")
        if project.suffix not in (".xcodeproj", ".xcworkspace") or not isinstance(scheme, str) or not LABEL.fullmatch(scheme):
            fail("DELIVERY_CONFIG", "Candidate verification requires a valid iOS project and scheme.", 2)
        return {**build, "xcodeProject": project.as_posix(), "scheme": scheme}
    if "gradleProject" in profile:
        build["gradleProject"] = checked_path(profile["gradleProject"]).as_posix()
    return {**build, "artifactKind": profile["artifactKind"]}


def _candidate_current(state, now=None):
    verification = state.get("verification")
    return (isinstance(verification, dict) and verification.get("outcome") == "passed"
            and all(is_digest(verification.get(key)) for key in ("reportSha256", "evidenceSha256", "verifierSha256"))
            and valid_manifest(verification.get("candidate"), state, now=time.time() if now is None else now))


def _plan(base, project, commit, profile_name):
    profile = load_profile(project, profile_name)
    tree = clean_commit(project, commit)
    delivery_id = sha(encode([profile_name, profile["fingerprint"], commit, tree]))
    folder = base / delivery_id
    folder.mkdir(mode=0o700, exist_ok=True)
    if not (folder / "state.json").exists():
        candidate_policy = {"candidatePolicySha256": profile["candidatePolicySha256"],
                            "buildConfiguration": _build_configuration(profile)} if profile["mode"] == "production" else {}
        write_json(folder / "state.json", {
            "deliveryId": delivery_id, "profile": profile_name, "profileDigest": profile["fingerprint"],
            "commit": commit, "tree": tree, "mode": profile["mode"], "platform": profile["platform"],
            "bundleId": profile["bundleId"], "destination": profile["destination"],
            "approvals": {}, "completed": {}, **candidate_policy,
        })
    return _status(base, _state(base, delivery_id)[1])


def _review(state):
    return {key: state[key] for key in (
        "deliveryId", "commit", "tree", "mode", "platform", "bundleId", "profileDigest",
    )}


def _input(project, state, work):
    if clean_commit(project, state["commit"]) != state["tree"]:
        fail("DELIVERY_SNAPSHOT", "Reviewed Git tree changed.")
    source = work / "source"
    snapshot(project, state["commit"], source)
    manifest = work / "review.json"
    write_json(manifest, _review(state))
    return source, manifest


def _verified(project, folder, profile, state):
    production = state["mode"] == "production"
    if "sign" in state["completed"] or (state.get("verification") and (not production or _candidate_current(state))):
        return
    with tempfile.TemporaryDirectory(prefix="verify-", dir=folder) as temp:
        work = Path(temp)
        source, manifest = _input(project, state, work)
        if production:
            request_id = secrets.token_hex(32)
            started = int(time.time())
            write_json(manifest, {**_review(state), "verificationId": request_id,
                                  "candidatePolicySha256": state["candidatePolicySha256"],
                                  "buildConfiguration": state["buildConfiguration"]})
            # Once a refresh starts, a failure must leave no usable sign approval.
            state.pop("verification", None)
            state["approvals"].pop("sign", None)
            state["verificationFailure"] = {"code": "VERIFICATION_FAILED"}
            write_json(folder / "state.json", state)
        raw = adapter_command(profile, [profile["verifier"], "verify", str(source), str(manifest)],
                              work, "DELIVERY_TEST_FAILED", env=environment(work), limit=65536)
        result = decode(raw, "DELIVERY_TEST_FAILED")
        tests = result.get("tests")
        evidence = result.get("reportSha256")
        if production:
            if result.get("outcome") == "failed":
                _record_verification_failure(folder, state, result.get("failure"))
            candidate = result.get("candidate")
            if not valid_manifest(candidate, state, now=time.time(), request_id=request_id, started=started):
                fail("DELIVERY_TEST_FAILED", "The reviewed snapshot lacks current candidate proof.", 1)
        if (result.get("outcome") != "passed" or type(result.get("exitCode")) is not int or result["exitCode"] != 0
                or result.get("commit") != state["commit"] or result.get("tree") != state["tree"]
                or type(tests) is not int or not 1 <= tests <= 10000000
                or not isinstance(evidence, str) or not DIGEST.fullmatch(evidence)):
            fail("DELIVERY_TEST_FAILED", "The reviewed snapshot lacks successful, matching test evidence.", 1)
        if production and tests != sum(proof["checks"] for proof in candidate["proofs"].values()):
            fail("DELIVERY_TEST_FAILED", "The candidate proof count does not match the verification result.", 1)
        state["verification"] = {
            "outcome": "passed", "tests": tests, "reportSha256": evidence, "evidenceSha256": sha(raw),
            "verifierSha256": file_sha(Path(profile["verifier"])),
        }
        if production:
            state["verification"]["candidate"] = candidate
            state.pop("verificationFailure", None)
        write_json(folder / "state.json", state)


def _record_verification_failure(folder, state, failure):
    failure = failure if isinstance(failure, dict) else {}
    kind, code = failure.get("kind"), failure.get("code")
    detail = {"code": code if isinstance(code, str) and code in FAILURE_CODES else "VERIFICATION_FAILED"}
    if isinstance(kind, str) and kind in REQUIRED_PROOFS | {"runner"}:
        detail["kind"] = kind
    state["verificationFailure"] = detail
    write_json(folder / "state.json", state)
    fail("DELIVERY_TEST_FAILED", f"Candidate verification failed ({detail['code']}).", 1)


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
        if state["mode"] == "production" and not _candidate_current(state):
            fail("DELIVERY_VERIFICATION_REQUIRED", "Candidate evidence expired before the signing build.", 3)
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


def _store_request(state, stage):
    request = {**_request(state, stage), "mode": state["mode"], "platform": state["platform"],
               "bundleId": state["bundleId"], "key": _operation_key(state, stage)}
    if stage != "upload":
        request["previousKey"] = _operation_key(state, STAGES[STAGES.index(stage) - 1])
    return request


def _observe_publish(folder, profile, state):
    verifier = profile.get("publishVerifier")
    bound = publish_proof.binding(state)
    if not verifier or bound is None or type(bound["betaCompletedAt"]) is not int:
        return None
    _file(folder, state["completed"]["sign"])
    with tempfile.TemporaryDirectory(prefix="publish-proof-", dir=folder) as temp:
        work = Path(temp)
        env = environment(work)
        manifest = work / "publish.json"
        write_json(manifest, _store_request(state, "publish"))
        try:
            target_result = decode(adapter_command(
                profile, [profile["distributor"], "publish-target", str(manifest)], work,
                "DELIVERY_PUBLISH_VERIFICATION", env=env, limit=8192), "DELIVERY_PUBLISH_VERIFICATION")
            target = target_result.get("target")
            if not publish_proof.valid_target(target, bound):
                return None
            request_id = secrets.token_hex(32)
            write_json(manifest, {"requestId": request_id, "binding": bound, "target": target})
            result = decode(adapter_command(
                profile, [verifier, "verify-publish", str(manifest)], work,
                "DELIVERY_PUBLISH_VERIFICATION", env=env, limit=65536), "DELIVERY_PUBLISH_VERIFICATION")
        except Fault:
            return None
        proof = result.get("proof")
        if (result.get("requestId") != request_id or result.get("outcome") != "verified"
                or not publish_proof.valid_proof(proof, bound, target, now=time.time())):
            return None
        return {"proof": proof, "sha256": sha(encode(proof)), "verifierSha256": file_sha(Path(verifier))}


def _save_publish_proof(folder, state, evidence):
    if state.get("publishProof") == evidence:
        return
    state["approvals"].pop("publish", None)
    state.pop("publishProof", None)
    if evidence is not None:
        state["publishProof"] = evidence
    write_json(folder / "state.json", state)


def _verify_publish(folder, profile, state):
    if state["mode"] != "production" or "beta" not in state["completed"]:
        fail("DELIVERY_PUBLISH_PREREQUISITE", "Complete production beta distribution before verifying publish evidence.", 3)
    if "publish" not in state["completed"]:
        _save_publish_proof(folder, state, _observe_publish(folder, profile, state))


def _recheck_publish(folder, profile, state, request):
    approved = state.get("publishProof")
    evidence = _observe_publish(folder, profile, state)
    _save_publish_proof(folder, state, evidence)
    if evidence is None:
        fail("DELIVERY_PUBLISH_VERIFICATION", "Independent publish evidence could not be confirmed.", 3)
    if approved != evidence or not _approved(state, "publish", _digest(state, "publish")):
        fail("DELIVERY_APPROVAL_REQUIRED", "Approve the current publish review digest in the local CLI.", 3)
    proof = evidence["proof"]
    request["publishEvidence"] = {"sha256": evidence["sha256"], "expiresAt": proof["expiresAt"],
                                  "target": proof["target"]}
    if state["platform"] == "ios":
        request["publishEvidence"]["storeVersionId"] = proof["materials"]["storeVersionId"]


def _distribution_result(raw, key):
    result = decode(raw, "DELIVERY_RECONCILE")
    if result.get("key") != key:
        fail("DELIVERY_RECONCILE", "The adapter response did not match the operation key.")
    status = result.get("state")
    if status == "succeeded":
        receipt = result.get("receipt")
        if not isinstance(receipt, str) or not receipt or len(receipt) > 4096:
            fail("DELIVERY_RECONCILE", "The adapter did not return a valid success receipt.")
        return status, {"receiptSha256": sha(receipt.encode("utf-8", "surrogatepass"))}
    if status == "pending" and result.get("reason") == "provider-write-required":
        return "provider-write-required", None
    if status in ("absent", "pending"):
        return status, None
    fail("DELIVERY_RECONCILE", "The adapter did not return a recognized operation state.")


def _journal(base, state, stage):
    return base / "operations" / (_operation_key(state, stage) + ".json")


def _require_approval(state, stage):
    if stage == "publish" and state["mode"] == "production" and not publish_proof.current(state, now=time.time()):
        fail("DELIVERY_PUBLISH_VERIFICATION", "Verify current internal install and publish evidence.", 3)
    if not _approved(state, stage, _digest(state, stage)):
        fail("DELIVERY_APPROVAL_REQUIRED", "Approve this exact stage review digest in the local CLI.", 3)


def _distribute(base, folder, profile, state, stage, mode):
    request = _request(state, stage)
    if request is None:
        fail("DELIVERY_APPROVAL_REQUIRED", "Complete the stage prerequisites before distribution.", 3)
    artifact = _file(folder, state["completed"]["sign"])
    key = _operation_key(state, stage)
    journal = _journal(base, state, stage)
    attempt = read_json(journal) if journal.exists() else None
    if attempt is None and mode != "execute":
        fail("DELIVERY_RECONCILE", "There is no prior attempt for this operation key.", 3)
    if attempt is not None and attempt.get("key") != key:
        fail("DELIVERY_STATE", "The stored distribution attempt has the wrong operation key.")
    if attempt is not None and (completed := attempt.get("completed")):
        state["completed"][stage] = completed
        write_json(folder / "state.json", state)
        return
    if mode == "retry" and attempt.get("observation") != "absent":
        fail("DELIVERY_RECONCILE", "Reconcile this operation and confirm absence before retrying.", 3)

    request = _store_request(state, stage)
    publish_evidence = attempt.get("publishEvidence") if attempt else None

    with tempfile.TemporaryDirectory(prefix="distribution-", dir=folder) as temp:
        work = Path(temp)
        manifest = work / "distribution.json"
        write_json(manifest, request)
        env = environment(work)

        def call_adapter(command, *paths):
            raw = adapter_command(profile, [profile["distributor"], command, str(manifest), *map(str, paths)],
                                  work, "DELIVERY_RECONCILE", env=env, limit=8192)
            return _distribution_result(raw, key)

        if attempt is not None:
            # A failed or interrupted observation invalidates any prior retry offer.
            write_json(journal, {**attempt, "observation": "pending"})
            observation, receipt = call_adapter("observe")
            if receipt is None:
                write_json(journal, {**attempt, "observation": observation})
            if mode == "approved-reconcile" and observation == "provider-write-required":
                _require_approval(state, stage)
                observation, receipt = call_adapter("reconcile")
                if receipt is None and observation != "absent":
                    write_json(journal, {**attempt, "observation": observation})

        if attempt is None or (mode == "retry" and observation == "absent"):
            _require_approval(state, stage)
            staged = work / artifact.name
            shutil.copyfile(artifact, staged)
            staged.chmod(0o400)
            if file_sha(staged) != request["sha256"]:
                fail("DELIVERY_ARTIFACT", "The staged distribution input failed its digest check.")
            if stage == "publish" and state["mode"] == "production":
                _recheck_publish(folder, profile, state, request)
                publish_evidence = request["publishEvidence"]
                write_json(manifest, request)
            journal.parent.mkdir(mode=0o700, exist_ok=True)
            # Consume the retry offer and keep the original operation journal before dispatch.
            attempt = attempt or {"key": key, "attempted": True, "dispatches": 0}
            attempt = {**attempt, "observation": "pending", "dispatches": attempt.get("dispatches", 1) + 1}
            if publish_evidence:
                attempt["publishEvidence"] = publish_evidence
            write_json(journal, attempt)
            _require_approval(state, stage)
            _, receipt = call_adapter("retry" if mode == "retry" else "submit", staged)
            if receipt is None:
                fail("DELIVERY_RECONCILE", "Distribution has no confirmed receipt. Reconcile the operation key.", 3)
        if receipt is None:
            return
        completed = {"operationKey": key, **receipt}
        if stage == "beta" and state["mode"] == "production":
            completed["completedAt"] = int(time.time())
        if stage == "publish" and publish_evidence:
            completed.update(publishProofSha256=publish_evidence["sha256"], target=publish_evidence["target"])
        write_json(journal, {**attempt, "observation": "succeeded", "completed": completed})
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
        if name == "delivery_observe":
            from .observation import observe
            return observe(profile, state)
        if name == "delivery_verify_publish":
            _verify_publish(folder, profile, state)
        elif name == "delivery_verify":
            _verified(project, folder, profile, state)
        elif name in ("delivery_execute", "delivery_reconcile"):
            stage = _stage(args.get("stage"))
            if name == "delivery_reconcile":
                mode = "approved-reconcile" if args.get("allowProviderWrite") is True else "reconcile"
            else:
                mode = "retry" if args.get("retry") is True else "execute"
            if stage == "sign" and mode != "execute":
                fail("DELIVERY_STAGE", "Reconciliation and retry apply only to store stages.", 2)
            if stage in state["completed"]:
                _file(folder, state["completed"]["sign"])
            elif stage == "sign" and state["mode"] == "production" and not _candidate_current(state):
                fail("DELIVERY_VERIFICATION_REQUIRED", "Verify current candidate evidence before signing.", 3)
            elif stage == "sign":
                _require_approval(state, stage)
                _sign(project, folder, profile, state)
            else:
                _distribute(base, folder, profile, state, stage, mode)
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
            if _digest(state, stage) != digest:
                fail("DELIVERY_APPROVAL_STALE", "Release evidence expired during approval.", 2)
            state["approvals"][stage] = {"digest": digest, "approvedAt": time.time()}
            write_json(folder / "state.json", state)
            return _status(base, state)
    except OSError:
        fail("DELIVERY_IO", "Local release state could not be read or written.")

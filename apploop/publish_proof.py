"""Validate the independent evidence required for a first production publish."""

import re

from .candidate import MAX_EVIDENCE_AGE, is_digest
from .delivery_support import LABEL, encode, sha

COMMON_TARGET = {"bundleId", "destination", "artifactSha256", "certificateSha256", "betaReceiptSha256"}
IOS_TARGET = {"version", "build", "buildId", "groupId"}
ANDROID_TARGET = {"versionCode", "track", "installedCertificateSha256"}
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){0,2}")
CHECKS = {"startup", "criticalPath", "permissionDenied", "recovery"}
MATERIALS = {"screenshots", "metadata", "reviewNotes", "privacyStatement", "permissionDisclosure"}


def _label(value):
    return isinstance(value, str) and LABEL.fullmatch(value) is not None


def _version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        return None
    parts = tuple(map(int, value.split(".")))
    return parts + (0,) * (3 - len(parts))


def _version_code(value):
    return type(value) is int and 1 <= value <= 2100000000


def binding(state):
    signed, beta = (state["completed"].get(stage) for stage in ("sign", "beta"))
    if not signed or not beta:
        return None
    return {
        **{key: state[key] for key in ("deliveryId", "platform", "bundleId", "destination", "profileDigest",
                                      "commit", "tree")},
        "candidateEvidenceSha256": state["verification"]["evidenceSha256"],
        "artifactSha256": signed["sha256"],
        "certificateSha256": signed["certificateSha256"],
        "betaReceiptSha256": beta["receiptSha256"],
        "betaCompletedAt": beta.get("completedAt"),
    }


def valid_target(target, bound):
    if not isinstance(target, dict) or not all(target.get(key) == bound[key] for key in COMMON_TARGET):
        return False
    if not all(is_digest(target[key]) for key in ("artifactSha256", "certificateSha256", "betaReceiptSha256")):
        return False
    if bound["platform"] == "ios":
        return (target.keys() == COMMON_TARGET | IOS_TARGET
                and all(_version(target[key]) is not None for key in ("version", "build"))
                and all(_label(target[key]) for key in ("buildId", "groupId")))
    return (bound["platform"] == "android" and target.keys() == COMMON_TARGET | ANDROID_TARGET
            and _version_code(target["versionCode"]) and _label(target["track"])
            and is_digest(target["installedCertificateSha256"]))


def _older(previous, target, platform):
    if not isinstance(previous, dict):
        return False
    if platform == "android":
        return (previous.keys() == {"versionCode"} and _version_code(previous["versionCode"])
                and previous["versionCode"] < target["versionCode"])
    if previous.keys() != {"version", "build"}:
        return False
    version, build = _version(previous["version"]), _version(previous["build"])
    return (version is not None and build is not None
            and (version, build) < (_version(target["version"]), _version(target["build"])))


def _observation(value, target, bound, now, *, upgrade=False):
    fields = {"outcome", "layer", "source", "target", "observedAt", "reportSha256", "checks"}
    if upgrade:
        fields |= {"previous", "progressPreserved"}
    else:
        fields.add("cleanInstall")
    if not isinstance(value, dict) or value.keys() != fields:
        return False
    source = "testflight" if bound["platform"] == "ios" else "google-play"
    checks = value["checks"]
    if (value["outcome"] != "passed" or value["layer"] != "physical" or value["source"] != source
            or value["target"] != target or not _recent(value["observedAt"], bound, now)
            or not is_digest(value["reportSha256"]) or not isinstance(checks, dict)
            or checks.keys() != CHECKS or any(result is not True for result in checks.values())):
        return False
    if upgrade:
        return value["progressPreserved"] is True and _older(value["previous"], target, bound["platform"])
    return value["cleanInstall"] is True


def _recent(observed, bound, now):
    beta = bound["betaCompletedAt"]
    return type(observed) is int and type(beta) is int and 0 <= beta <= observed <= now


def _materials(value, bound, now):
    fields = {"observedAt", "responsibleConfirmationSha256", "items"}
    if bound["platform"] == "ios":
        fields.add("storeVersionId")
    if (not isinstance(value, dict) or value.keys() != fields
            or not _recent(value["observedAt"], bound, now)
            or not is_digest(value["responsibleConfirmationSha256"])
            or bound["platform"] == "ios" and not _label(value["storeVersionId"])):
        return False
    items = value["items"]
    return (isinstance(items, dict) and items.keys() == MATERIALS
            and all(is_digest(digest) for digest in items.values()))


def valid_proof(proof, bound, target, *, now):
    fields = {"version", "bindingSha256", "target", "install", "upgrade", "materials", "expiresAt"}
    if (not isinstance(proof, dict) or proof.keys() != fields or type(proof["version"]) is not int
            or proof["version"] != 1 or proof["bindingSha256"] != sha(encode(bound))
            or proof["target"] != target or not valid_target(target, bound)):
        return False
    expires = proof["expiresAt"]
    install, upgrade, materials = (proof[key] for key in ("install", "upgrade", "materials"))
    return (type(expires) is int and now < expires
            and _observation(install, target, bound, now)
            and _observation(upgrade, target, bound, now, upgrade=True)
            and install["reportSha256"] != upgrade["reportSha256"]
            and _materials(materials, bound, now)
            and expires <= min(value["observedAt"] for value in (install, upgrade, materials)) + MAX_EVIDENCE_AGE)


def current(state, *, now):
    evidence = state.get("publishProof")
    if not isinstance(evidence, dict) or not isinstance(evidence.get("proof"), dict):
        return False
    proof = evidence["proof"]
    try:
        bound = binding(state)
        return (bound is not None and is_digest(evidence.get("verifierSha256"))
                and is_digest(evidence.get("sha256"))
                and evidence["sha256"] == sha(encode(proof))
                and valid_proof(proof, bound, proof.get("target"), now=now))
    except (KeyError, TypeError, ValueError):
        return False
